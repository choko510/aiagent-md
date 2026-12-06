import { useEffect, useState } from "react";
import type { SafeStartStorageState } from "./safeStart";
import { BUILTIN_THEME_LIST } from "./themes";
import type { ThemeManifestV1 } from "./types";

export interface TrustedApprovalItem {
  readonly id: string;
  readonly title: string;
  readonly toolKey: string;
  readonly riskClass: string;
  readonly requestSha256: string;
  readonly safeSummary: string;
  readonly status: "WAITING_APPROVAL" | "MOCK_APPROVED" | "MOCK_REJECTED";
}

export interface TrustedShellProps {
  readonly activeTheme: ThemeManifestV1;
  readonly safeMode: boolean;
  readonly safeStartState: SafeStartStorageState;
  readonly recoveryBanner: string | null;
  readonly emergencyStopped: boolean;
  readonly approvals: readonly TrustedApprovalItem[];
  readonly onSelectBuiltInTheme: (themeId: string) => void;
  readonly onTryCandidateTheme: (rawJson: string) => void;
  readonly onEmergencyStopToggle: () => void;
  readonly onEmergencyReset: () => void;
  readonly onMockApprovalDecision: (id: string, approve: boolean) => void;
  readonly onOpenSandboxDialog?: () => void;
  readonly onSwitchToClassic: () => void;
}

export default function TrustedShell({
  activeTheme,
  safeMode,
  safeStartState,
  recoveryBanner,
  emergencyStopped,
  approvals,
  onSelectBuiltInTheme,
  onTryCandidateTheme,
  onEmergencyStopToggle,
  onEmergencyReset,
  onMockApprovalDecision,
  onOpenSandboxDialog,
  onSwitchToClassic,
}: TrustedShellProps) {
  const [authDialogOpen, setAuthDialogOpen] = useState(false);
  const [approvalDialogOpen, setApprovalDialogOpen] = useState(false);
  const [themeDialogOpen, setThemeDialogOpen] = useState(false);
  const [candidateThemeText, setCandidateThemeText] = useState("");

  const pendingApprovals = approvals.filter((a) => a.status === "WAITING_APPROVAL");

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setAuthDialogOpen(false);
        setApprovalDialogOpen(false);
        setThemeDialogOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  return (
    <>
      <div
        className="v8-trusted-bar"
        role="region"
        aria-label="保護された信頼済みコントロール (Auth / Approval / Stop / Safe-Start)"
        data-testid="v8-trusted-bar"
      >
        <div className="v8-trusted-group">
          <span className="v8-trusted-badge" data-testid="v8-scaffold-badge">
            TRUSTED SHELL · WAVE1_SCAFFOLD_PROJECTION
          </span>
          {safeMode && (
            <span className="v8-trusted-badge v8-trusted-badge-warn" data-testid="v8-safemode-pill">
              SAFE_MODE
            </span>
          )}
          {emergencyStopped && (
            <span className="v8-trusted-badge v8-trusted-badge-danger" data-testid="v8-stopped-pill">
              STOPPED (ローカル停止中)
            </span>
          )}
        </div>

        <div className="v8-trusted-actions">
          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            data-testid="v8-trusted-auth-btn"
            onClick={() => setAuthDialogOpen(true)}
          >
            認証状態 (未接続/Scaffold)
          </button>

          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            data-testid="v8-trusted-approval-btn"
            onClick={() => setApprovalDialogOpen(true)}
          >
            承認キュー ({pendingApprovals.length})
          </button>

          <button
            type="button"
            className={`v8-protected-control v8-protected-stop ${emergencyStopped ? "is-stopped" : ""}`}
            data-testid="v8-trusted-stop-btn"
            onClick={onEmergencyStopToggle}
          >
            {emergencyStopped ? "停止解除 (ローカル)" : "緊急停止"}
          </button>

          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            data-testid="v8-trusted-theme-btn"
            onClick={() => setThemeDialogOpen(true)}
          >
            テーマ・Safe-Start ({activeTheme.base})
          </button>

          {onOpenSandboxDialog && (
            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-open-sandbox-btn"
              onClick={onOpenSandboxDialog}
            >
              IR/Theme検証
            </button>
          )}

          <a
            href="?ui=classic"
            className="v8-protected-control v8-classic-link"
            data-testid="v8-classic-link"
            onClick={(e) => {
              e.preventDefault();
              onSwitchToClassic();
            }}
          >
            Classic Console
          </a>
        </div>
      </div>

      {recoveryBanner && (
        <div className="v8-safestart-banner" role="alert" data-testid="v8-safestart-banner">
          <span>{recoveryBanner}</span>
          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            data-testid="v8-safestart-reset-btn"
            onClick={onEmergencyReset}
          >
            Built-in へリセット (Ctrl+Alt+Shift+R)
          </button>
        </div>
      )}

      {authDialogOpen && (
        <div className="v8-dialog-backdrop" onClick={() => setAuthDialogOpen(false)}>
          <div
            className="v8-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-auth-dialog-title"
            data-testid="v8-auth-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-auth-dialog-title">Trusted Auth Boundary (Wave 1)</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="認証ダイアログを閉じる"
                onClick={() => setAuthDialogOpen(false)}
              >
                ✕
              </button>
            </div>
            <p className="v8-dialog-desc">
              認証・HttpOnly Cookie・CSRF トークン管理は Trusted Shell の専管境界です。AI 生成 UI やテーマはトークン・Cookie を読み取りまたは改変できません。
            </p>
            <div className="v8-dialog-meta">
              <div>モード: WAVE1_SCAFFOLD_PROJECTION (ライブ接続は Wave 2)</div>
              <div>ライブ認証操作を行う場合は Classic Console を利用できます。</div>
            </div>
            <div className="v8-dialog-foot">
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                onClick={onSwitchToClassic}
              >
                Classic Console で認証
              </button>
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                onClick={() => setAuthDialogOpen(false)}
              >
                閉じる
              </button>
            </div>
          </div>
        </div>
      )}

      {approvalDialogOpen && (
        <div className="v8-dialog-backdrop" onClick={() => setApprovalDialogOpen(false)}>
          <div
            className="v8-dialog v8-dialog-wide"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-approval-dialog-title"
            data-testid="v8-approval-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-approval-dialog-title">Trusted Approval Queue (Wave 1 Scaffold)</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="承認ダイアログを閉じる"
                onClick={() => setApprovalDialogOpen(false)}
              >
                ✕
              </button>
            </div>
            <p className="v8-dialog-desc">
              外部書き込み・予約・送金などの個別承認は Trusted Shell の専管です（Wave 1 ではモック投影のみ・実副作用は実行されません）。
            </p>
            <div className="v8-approval-list">
              {approvals.map((item) => (
                <div key={item.id} className="v8-approval-card" data-testid={`v8-approval-item-${item.id}`}>
                  <div className="v8-approval-head">
                    <strong>{item.title}</strong>
                    <span className="v8-ir-badge v8-ir-badge-warning">{item.status}</span>
                  </div>
                  <div className="v8-approval-meta">
                    <span>toolKey: {item.toolKey}</span>
                    <span>risk: {item.riskClass}</span>
                    <span>sha256: {item.requestSha256.slice(0, 12)}...</span>
                  </div>
                  <pre className="v8-approval-summary">{item.safeSummary}</pre>
                  {item.status === "WAITING_APPROVAL" && (
                    <div className="v8-approval-btns">
                      <button
                        type="button"
                        className="v8-protected-control v8-protected-btn"
                        data-testid={`v8-approve-mock-${item.id}`}
                        onClick={() => onMockApprovalDecision(item.id, true)}
                      >
                        モック承認 (投影のみ)
                      </button>
                      <button
                        type="button"
                        className="v8-protected-control v8-protected-stop"
                        data-testid={`v8-reject-mock-${item.id}`}
                        onClick={() => onMockApprovalDecision(item.id, false)}
                      >
                        モック却下
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>
            <div className="v8-dialog-foot">
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                onClick={() => setApprovalDialogOpen(false)}
              >
                閉じる
              </button>
            </div>
          </div>
        </div>
      )}

      {themeDialogOpen && (
        <div className="v8-dialog-backdrop" onClick={() => setThemeDialogOpen(false)}>
          <div
            className="v8-dialog v8-dialog-wide"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-theme-dialog-title"
            data-testid="v8-theme-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-theme-dialog-title">テーマ切替 &amp; Safe-Start 診断</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="テーマダイアログを閉じる"
                onClick={() => setThemeDialogOpen(false)}
              >
                ✕
              </button>
            </div>

            <div className="v8-theme-picker" role="group" aria-label="組み込みテーマ">
              {BUILTIN_THEME_LIST.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  className={`v8-theme-chip ${activeTheme.id === t.id ? "active" : ""}`}
                  data-testid={`v8-theme-option-${t.base}`}
                  aria-pressed={activeTheme.id === t.id}
                  onClick={() => onSelectBuiltInTheme(t.id)}
                >
                  {t.name}
                </button>
              ))}
            </div>

            <div className="v8-safestart-diag" data-testid="v8-safestart-diag">
              <div>LKG Theme: <code>{safeStartState.lkgThemeId}</code></div>
              <div>Active Theme: <code>{activeTheme.id}</code></div>
              <div>Startup Attempts: <code>{safeStartState.startupAttempts}</code></div>
              <div>Quarantined Themes: <code>{safeStartState.quarantinedThemeIds.join(", ") || "なし"}</code></div>
              <div>Quarantined Surfaces: <code>{safeStartState.quarantinedSurfaceIds.join(", ") || "なし"}</code></div>
            </div>

            <label className="v8-ir-field">
              <span className="v8-ir-field-label">外部/ユーザー ThemeManifestV1 JSON 検証テスト</span>
              <textarea
                className="v8-ir-input"
                rows={4}
                placeholder='{"schemaVersion": 1, ...}'
                value={candidateThemeText}
                data-testid="v8-candidate-theme-input"
                onChange={(e) => setCandidateThemeText(e.target.value)}
              />
            </label>

            <div className="v8-dialog-foot">
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                data-testid="v8-apply-candidate-theme-btn"
                onClick={() => {
                  if (candidateThemeText.trim()) {
                    onTryCandidateTheme(candidateThemeText);
                  }
                }}
              >
                候補テーマを検証して適用
              </button>
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                data-testid="v8-theme-emergency-reset-btn"
                onClick={onEmergencyReset}
              >
                緊急リセット (Ctrl+Alt+Shift+R)
              </button>
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                onClick={() => setThemeDialogOpen(false)}
              >
                閉じる
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
