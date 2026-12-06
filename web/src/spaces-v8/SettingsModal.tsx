import { type FormEvent, useEffect, useState } from "react";
import { BUILTIN_THEME_LIST } from "../ui-engine/themes";
import type { SettingsModalProps } from "./componentContracts";
import type { ConsoleToolTarget } from "./contracts";

const CONSOLE_TOOL_ITEMS: ReadonlyArray<{
  tool: ConsoleToolTarget;
  label: string;
  desc: string;
}> = [
  { tool: "development", label: "Development (ntlint)", desc: "自律開発・DAG・ntlint検査" },
  { tool: "browser", label: "Browser", desc: "ブラウザ操作・Live Observation" },
  { tool: "device", label: "Device", desc: "デバイス接続・承認" },
  { tool: "memory", label: "Memory", desc: "メモリ・同意・ポリシー管理" },
  { tool: "connectors", label: "Connectors", desc: "外部コネクタ・Webhook連携" },
  { tool: "marketplace", label: "Marketplace", desc: "拡張機能・MCP探索" },
  { tool: "installed", label: "Installed", desc: "導入済みSkills・MCP管理" },
  { tool: "multimodal", label: "Multimodal", desc: "文書取り込み・検疫・根拠" },
  { tool: "settings", label: "Settings", desc: "システム状態・モデル診断" },
  { tool: "tasks", label: "Tasks", desc: "タスク一覧・承認キュー" },
];

type ExtendedSettingsModalProps = SettingsModalProps & {
  activeCustomThemeName?: string | null;
  onToggleSafeMode?: () => void;
  onOpenStudio?: () => void;
};

export default function SettingsModal({
  open,
  session,
  apiFetch,
  themeId,
  safeMode,
  activeCustomThemeName = null,
  onSelectTheme,
  onEmergencyResetTheme,
  onToggleSafeMode,
  onOpenStudio,
  onOpenClassicMode,
  onOpenConsoleTool,
  onLogin,
  onLogout,
  onRefreshSession,
  onClose,
}: ExtendedSettingsModalProps) {
  const [tokenInput, setTokenInput] = useState("");
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [diagStatus, setDiagStatus] = useState<string | null>(null);
  const [diagBusy, setDiagBusy] = useState(false);

  useEffect(() => {
    if (!open) {
      setTokenInput("");
      setAuthError(null);
      setDiagStatus(null);
      return;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const handleLoginSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = tokenInput.trim();
    if (!trimmed || authBusy) return;
    setAuthBusy(true);
    setAuthError(null);
    try {
      const ok = await onLogin(trimmed);
      if (ok) {
        setTokenInput("");
      } else {
        setAuthError("トークン認証に失敗しました。トークンを確認してください。");
      }
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "認証処理中にエラーが発生しました");
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLogoutClick = async () => {
    if (authBusy) return;
    setAuthBusy(true);
    setAuthError(null);
    try {
      await onLogout();
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "ログアウトに失敗しました");
    } finally {
      setAuthBusy(false);
    }
  };

  const handleRefreshClick = async () => {
    if (authBusy) return;
    setAuthBusy(true);
    setAuthError(null);
    try {
      await onRefreshSession();
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "セッション確認に失敗しました");
    } finally {
      setAuthBusy(false);
    }
  };

  const handleSystemStatusCheck = async () => {
    if (diagBusy) return;
    setDiagBusy(true);
    setDiagStatus(null);
    try {
      const res = await apiFetch<{ environmentLabel?: string; profile?: string }>("/v1/system/status");
      setDiagStatus(`接続OK: ${res.environmentLabel ?? res.profile ?? "ready"}`);
    } catch (err) {
      setDiagStatus(err instanceof Error ? `取得失敗: ${err.message}` : "システム状態の取得に失敗しました");
    } finally {
      setDiagBusy(false);
    }
  };

  return (
    <div
      className="v8-dialog-backdrop"
      data-testid="v8-settings-backdrop"
      onClick={onClose}
    >
      <div
        className="v8-dialog v8-dialog-wide v8-settings-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="v8-settings-title"
        data-testid="v8-settings-modal"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="v8-dialog-head">
          <div className="v8-settings-title-wrap">
            <h2 id="v8-settings-title">Spaces V8 設定・ツール</h2>
            {safeMode && (
              <span
                className="v8-trusted-badge v8-trusted-badge-warn"
                data-testid="v8-settings-safemode-badge"
              >
                SAFE_MODE
              </span>
            )}
          </div>
          <button
            type="button"
            className="v8-icon-btn"
            aria-label="設定を閉じる"
            data-testid="v8-settings-close"
            onClick={onClose}
          >
            ✕
          </button>
        </div>

        <section className="v8-settings-section" aria-label="認証セッション">
          <div className="v8-settings-section-head">
            <h3>認証セッション</h3>
            <span
              className={`v8-ir-badge ${session?.authenticated ? "v8-ir-badge-success" : "v8-ir-badge-warning"}`}
              data-testid="v8-auth-status"
            >
              {session?.authenticated ? "認証済み" : "未認証"}
            </span>
          </div>

          {session?.authenticated ? (
            <div className="v8-dialog-meta">
              <div>モード: {session.authMode ?? "session"}</div>
              {session.tenantId && <div>Tenant: {session.tenantId}</div>}
              {session.userId && <div>User: {session.userId}</div>}
              {session.workspaceId && <div>Workspace: {session.workspaceId}</div>}
              {session.expiresAt && (
                <div>有効期限: {new Date(session.expiresAt).toLocaleString("ja-JP")}</div>
              )}
              <div className="v8-settings-btn-row">
                <button
                  type="button"
                  className="v8-pill-btn"
                  disabled={authBusy}
                  data-testid="v8-auth-refresh"
                  onClick={() => void handleRefreshClick()}
                >
                  状態更新
                </button>
                <button
                  type="button"
                  className="v8-pill-btn"
                  disabled={authBusy}
                  data-testid="v8-auth-logout"
                  onClick={() => void handleLogoutClick()}
                >
                  ログアウト
                </button>
              </div>
            </div>
          ) : (
            <form
              className="v8-settings-auth-form"
              data-testid="v8-auth-login-form"
              onSubmit={(e) => void handleLoginSubmit(e)}
            >
              <label className="v8-ir-field">
                <span className="v8-ir-field-label">
                  API Bearer トークン (HttpOnly Cookie セッションへ交換します)
                </span>
                <input
                  type="password"
                  className="v8-ir-input"
                  value={tokenInput}
                  placeholder="aiag_..."
                  autoComplete="off"
                  data-testid="v8-auth-token-input"
                  onChange={(e) => setTokenInput(e.target.value)}
                />
              </label>
              <div className="v8-settings-btn-row">
                <button
                  type="submit"
                  className="v8-send-btn"
                  disabled={authBusy || !tokenInput.trim()}
                  data-testid="v8-auth-login-submit"
                >
                  {authBusy ? "認証中..." : "セッション開始"}
                </button>
                <button
                  type="button"
                  className="v8-pill-btn"
                  disabled={authBusy}
                  data-testid="v8-auth-refresh"
                  onClick={() => void handleRefreshClick()}
                >
                  状態更新
                </button>
              </div>
            </form>
          )}

          {authError && (
            <div className="v8-inline-error" role="alert" data-testid="v8-auth-error">
              {authError}
            </div>
          )}
        </section>

        <section className="v8-settings-section" aria-label="テーマとSafe-Start">
          <h3>テーマ &amp; Safe-Start</h3>
          {activeCustomThemeName && (
            <div className="v8-dialog-meta" data-testid="v8-settings-active-custom-theme">
              <span>
                アクティブなカスタムテーマ: <strong>{activeCustomThemeName}</strong>
              </span>
            </div>
          )}
          <div className="v8-theme-picker" role="group" aria-label="テーマ選択">
            {BUILTIN_THEME_LIST.map((t) => (
              <button
                key={t.id}
                type="button"
                className={`v8-theme-chip ${themeId === t.id ? "active" : ""}`}
                aria-pressed={themeId === t.id}
                data-testid={`v8-settings-theme-${t.id}`}
                onClick={() => onSelectTheme(t.id as typeof themeId)}
              >
                {t.name}
              </button>
            ))}
          </div>

          <div className="v8-settings-btn-row">
            {onOpenStudio && (
              <button
                type="button"
                className="v8-pill-btn"
                disabled={!session?.authenticated}
                data-testid="v8-settings-open-studio"
                onClick={onOpenStudio}
              >
                UI カスタマイズ Studio / 拡張管理
              </button>
            )}
            {onToggleSafeMode && (
              <button
                type="button"
                className="v8-pill-btn"
                data-testid="v8-settings-toggle-safemode"
                onClick={onToggleSafeMode}
              >
                {safeMode ? "Safe-Start 解除" : "Safe-Start 有効化"}
              </button>
            )}
            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-settings-emergency-reset"
              onClick={onEmergencyResetTheme}
            >
              Safe-Start 緊急リセット
            </button>
            <button
              type="button"
              className="v8-protected-control v8-classic-link"
              data-testid="v8-settings-classic-mode"
              onClick={onOpenClassicMode}
            >
              Classic Consoleへ戻す
            </button>
            <button
              type="button"
              className="v8-pill-btn"
              disabled={diagBusy}
              data-testid="v8-settings-diag-check"
              onClick={() => void handleSystemStatusCheck()}
            >
              {diagBusy ? "診断中..." : "システム状態確認"}
            </button>
          </div>
          {diagStatus && (
            <div className="v8-dialog-meta" data-testid="v8-settings-diag-result">
              {diagStatus}
            </div>
          )}
        </section>

        <section className="v8-settings-section" aria-label="Console ツール直接起動">
          <h3>Console ツールを開く</h3>
          <div className="v8-console-tools-grid" data-testid="v8-console-tools-grid">
            {CONSOLE_TOOL_ITEMS.map((item) => (
              <button
                key={item.tool}
                type="button"
                className="v8-console-tool-btn"
                data-testid={`v8-console-tool-${item.tool}`}
                onClick={() => onOpenConsoleTool(item.tool)}
              >
                <strong>{item.label}</strong>
                <span>{item.desc}</span>
              </button>
            ))}
          </div>
        </section>
      </div>
    </div>
  );
}
