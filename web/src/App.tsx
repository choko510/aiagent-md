import { Component, lazy, type ReactNode, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  createClientRequest,
  createClientRequestWithStatus,
  revokeAllObjectUrls,
  type SessionInfo,
} from "./api/client";
import AuthSessionBar from "./components/AuthSessionBar";
import ConsoleView, { type SubTab } from "./ConsoleView";

const InstalledExtensionsPanel = lazy(() => import("./components/InstalledExtensionsPanel"));
const MarketplacePanel = lazy(() => import("./components/MarketplacePanel"));
const SettingsView = lazy(() => import("./components/SettingsView"));
const MultimodalView = lazy(() => import("./MultimodalView"));
const V8ShellScaffold = lazy(() => import("./ui-engine/V8ShellScaffold"));
const SpacesV8App = lazy(() => import("./spaces-v8/SpacesV8App"));

type UiMode = "classic" | "v8" | "v8-sandbox";

function readInitialUiMode(): UiMode {
  if (typeof window === "undefined") return "classic";
  try {
    const raw = new URLSearchParams(window.location.search).get("ui");
    if (raw === "v8") return "v8";
    if (raw === "v8-sandbox") return "v8-sandbox";
    return "classic";
  } catch {
    return "classic";
  }
}

class V8TopErrorBoundary extends Component<
  { onRecoverClassic: () => void; children: ReactNode },
  { hasError: boolean; message: string | null }
> {
  constructor(props: { onRecoverClassic: () => void; children: ReactNode }) {
    super(props);
    this.state = { hasError: false, message: null };
  }

  static getDerivedStateFromError(err: Error) {
    return { hasError: true, message: err.message || "Unexpected V8 shell error" };
  }

  override render() {
    if (this.state.hasError) {
      return (
        <div className="content" role="alert" data-testid="v8-top-fallback">
          <div className="banner banner-error">
            V8 Shell 初期化エラーを検出しました ({this.state.message})。安全な Classic Console または Safe-Start へ退避できます。
          </div>
          <div className="btn-row">
            <a href="?ui=v8&safe_mode=1" className="primary-button">
              Safe-Start で再起動
            </a>
            <button type="button" className="secondary-btn" onClick={this.props.onRecoverClassic}>
              Classic Console へ戻る
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

type AppTab = "console" | "settings" | "marketplace" | "installed" | "multimodal";
const VALID_APP_TABS = new Set<string>(["console", "settings", "marketplace", "installed", "multimodal"]);

function readInitialAppTab(): AppTab {
  if (typeof window === "undefined") return "console";
  try {
    const raw = new URLSearchParams(window.location.search).get("tab");
    return raw && VALID_APP_TABS.has(raw) ? (raw as AppTab) : "console";
  } catch {
    return "console";
  }
}

function syncAppTabUrl(tab: AppTab): void {
  if (typeof window === "undefined") return;
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("tab", tab);
    if (tab !== "console") {
      url.searchParams.delete("sub");
      url.searchParams.delete("task");
    }
    window.history.replaceState(null, "", url.toString());
  } catch {
    // ignore
  }
}

export default function App() {
  const [uiMode, setUiMode] = useState<UiMode>(() => readInitialUiMode());

  const handleSwitchToClassic = useCallback(() => {
    if (typeof window !== "undefined") {
      try {
        const url = new URL(window.location.href);
        url.searchParams.set("ui", "classic");
        url.searchParams.delete("safe_mode");
        window.history.replaceState(null, "", url.toString());
      } catch {
        // ignore
      }
    }
    setUiMode("classic");
  }, []);

  if (uiMode === "v8" || uiMode === "v8-sandbox") {
    return (
      <V8TopErrorBoundary onRecoverClassic={handleSwitchToClassic}>
        <Suspense
          fallback={
            <div className="content">
              <div className="panel">
                <p className="muted">Spaces V8 UI Engine を読み込み中です...</p>
              </div>
            </div>
          }
        >
          {uiMode === "v8" ? (
            <SpacesV8App onSwitchToClassic={handleSwitchToClassic} />
          ) : (
            <V8ShellScaffold onSwitchToClassic={handleSwitchToClassic} />
          )}
        </Suspense>
      </V8TopErrorBoundary>
    );
  }

  return <ClassicApp />;
}

function ClassicApp() {
  const [tab, setTab] = useState<AppTab>(() => readInitialAppTab());
  const [requestedConsoleSubTab, setRequestedConsoleSubTab] = useState<{ tab: SubTab; seq: number } | null>(null);

  const [session, setSession] = useState<SessionInfo | null>(null);
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const csrfRef = useRef<string | null>(null);
  const sessionRef = useRef<SessionInfo | null>(null);
  sessionRef.current = session;

  const handleUnauthorized = useCallback(() => {
    csrfRef.current = null;
    setSession(null);
    revokeAllObjectUrls();
  }, []);

  const handleSharedSessionChange = useCallback((next: SessionInfo | null, csrf: string | null) => {
    csrfRef.current = csrf;
    setSession(next);
  }, []);

  const apiFetch = useMemo(
    () => createClientRequest(() => csrfRef.current, handleUnauthorized),
    [handleUnauthorized],
  );
  const apiFetchWithStatus = useMemo(
    () => createClientRequestWithStatus(() => csrfRef.current, handleUnauthorized),
    [handleUnauthorized],
  );

  const refreshSession = useCallback(async (): Promise<boolean> => {
    setAuthBusy(true);
    setAuthError(null);
    try {
      const info = await apiFetch<SessionInfo>("/v1/auth/session");
      const prev = sessionRef.current;
      if (
        prev?.authenticated &&
        info.authenticated &&
        (prev.tenantId !== info.tenantId || prev.userId !== info.userId || prev.workspaceId !== info.workspaceId)
      ) {
        revokeAllObjectUrls();
      }
      csrfRef.current = info.csrfToken ?? null;
      const ok = Boolean(info.authenticated);
      setSession(ok ? info : null);
      return ok;
    } catch {
      csrfRef.current = null;
      setSession(null);
      return false;
    } finally {
      setAuthBusy(false);
    }
  }, [apiFetch]);

  useEffect(() => {
    syncAppTabUrl(tab);
    if (tab !== "console") {
      void refreshSession();
    }
  }, [tab, refreshSession]);

  async function handleLogin(token: string): Promise<boolean> {
    setAuthBusy(true);
    setAuthError(null);
    try {
      const info = await apiFetch<SessionInfo>("/v1/auth/session", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      csrfRef.current = info.csrfToken ?? null;
      setSession(info);
      return true;
    } catch (err) {
      setAuthError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      return false;
    } finally {
      setAuthBusy(false);
    }
  }

  async function handleLogout() {
    setAuthBusy(true);
    setAuthError(null);
    try {
      await apiFetch("/v1/auth/session", { method: "DELETE" });
      csrfRef.current = null;
      setSession(null);
      revokeAllObjectUrls();
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 401) {
        csrfRef.current = null;
        setSession(null);
        revokeAllObjectUrls();
      } else {
        setAuthError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      }
    } finally {
      setAuthBusy(false);
    }
  }

  function openConnectorsTab() {
    setRequestedConsoleSubTab((prev) => ({ tab: "connectors", seq: (prev?.seq ?? 0) + 1 }));
    setTab("console");
  }

  const sectionLabel =
    tab === "console" || tab === "settings"
      ? "ワークスペース"
      : tab === "multimodal"
        ? "文書"
        : "拡張機能";
  const breadcrumbLabel =
    tab === "console"
      ? "Control Console"
      : tab === "settings"
        ? "設定・システム状態"
        : tab === "marketplace"
          ? "Marketplace"
          : tab === "installed"
            ? "追加済み"
            : "Multimodal Ingestion";
  const pillLabel =
    tab === "console"
      ? "Control Plane /v1"
      : tab === "settings"
        ? "Diagnostics (Read-Only)"
        : tab === "marketplace"
          ? "Sentinel Proxy + 検疫"
          : tab === "installed"
            ? "Lifecycle / MCP Registry"
            : "Quarantine → Verified";

  return (
    <div className="shell">
      <aside className="sidebar" aria-label="メインナビゲーション">
        <div className="logo">
          <span className="logo-mark" aria-hidden="true">
            ✦
          </span>
          <span>
            aiagent<span className="logo-muted">.md</span>
          </span>
        </div>
        <div className="section-label">ワークスペース</div>
        <button
          type="button"
          className={tab === "console" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("console")}
          aria-label="Control Console"
          aria-current={tab === "console" ? "page" : undefined}
          data-testid="nav-console"
        >
          <span aria-hidden="true">▦</span> Control Console
        </button>
        <button
          type="button"
          className={tab === "settings" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("settings")}
          aria-label="設定・システム状態"
          aria-current={tab === "settings" ? "page" : undefined}
          data-testid="nav-settings"
        >
          <span aria-hidden="true">⚙</span> 設定・システム状態
        </button>
        <div className="section-label second-label">拡張機能</div>
        <button
          type="button"
          className={tab === "marketplace" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("marketplace")}
          aria-label="Marketplace"
          aria-current={tab === "marketplace" ? "page" : undefined}
          data-testid="nav-marketplace"
        >
          <span aria-hidden="true">◈</span> Marketplace
        </button>
        <button
          type="button"
          className={tab === "installed" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("installed")}
          aria-label="追加済み拡張機能"
          aria-current={tab === "installed" ? "page" : undefined}
          data-testid="nav-installed"
        >
          <span aria-hidden="true">▤</span> 追加済み
        </button>
        <div className="section-label second-label">文書</div>
        <button
          type="button"
          className={tab === "multimodal" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("multimodal")}
          aria-label="Multimodal Ingestion"
          aria-current={tab === "multimodal" ? "page" : undefined}
          data-testid="nav-multimodal"
        >
          <span aria-hidden="true">▧</span> Multimodal
        </button>
        <div className="sidebar-bottom">Control Plane &amp; Extensions</div>
      </aside>

      <main className="main">
        <header className="topbar">
          <span>
            {sectionLabel} <span className="breadcrumb">/ {breadcrumbLabel}</span>
          </span>
          <span className="preview-pill">{pillLabel}</span>
        </header>

        {tab === "console" && (
          <div className="content">
            <div className="eyebrow">CONTROL PLANE CONSOLE</div>
            <h1>エージェント実行・承認・セッション管理</h1>
            <p className="lead">タスク投入、オーナー承認、Browser Takeover、Campaign/Watch、Capability 状態を管理します。</p>
            <ConsoleView
              requestedSubTab={requestedConsoleSubTab}
              sharedSession={session}
              sharedAuthBusy={authBusy}
              onSharedSessionChange={handleSharedSessionChange}
            />
          </div>
        )}

        {tab !== "console" && (
          <Suspense
            fallback={
              <div className="content">
                <div className="panel">
                  <p className="muted">画面を読み込み中です...</p>
                </div>
              </div>
            }
          >
            {tab === "settings" && (
              <div className="content">
                <div className="eyebrow">SYSTEM DIAGNOSTICS &amp; AVAILABILITY</div>
                <h1>設定・システム状態</h1>
                <p className="lead">
                  DB スキーマ整合、Model Provider、資源ガバナンス、各機能の可用性と復旧手順を確認します。
                </p>
                {authError && (
                  <div className="banner banner-error" role="alert">
                    {authError}
                  </div>
                )}
                <SettingsView
                  session={session}
                  authBusy={authBusy}
                  apiFetch={apiFetch}
                  onLogin={handleLogin}
                  onLogout={handleLogout}
                  onRefreshSession={refreshSession}
                />
              </div>
            )}

            {tab === "multimodal" && (
              <div className="content">
                <div className="eyebrow">SAFE MULTIMODAL INGESTION</div>
                <h1>文書を、検証済みの根拠に。</h1>
                <p className="lead">
                  アップロード、検疫、形式検出、独立検証、引用までを一つの流れで確認します。未検証の値は推測せず unknown
                  として残します。
                </p>
                <MultimodalView sharedSession={session} onSharedSessionChange={handleSharedSessionChange} />
              </div>
            )}

            {tab === "marketplace" && (
              <div className="content">
                <div className="eyebrow">EXTENSION MARKETPLACE</div>
                <h1>エージェントに、新しい拡張を安全に。</h1>
                <p className="lead">
                  ClawHub・Official MCP Registry・Pinned GitHub から検疫付きで取り込み、人間による明示承認後に導入します。
                </p>
                <AuthSessionBar
                  session={session}
                  busy={authBusy}
                  onLogin={handleLogin}
                  onLogout={handleLogout}
                  onRefresh={refreshSession}
                />
                {authError && <div className="banner danger">{authError}</div>}
                <MarketplacePanel
                  apiFetch={apiFetch}
                  apiFetchWithStatus={apiFetchWithStatus}
                  authenticated={Boolean(session?.authenticated)}
                  onOpenInstalled={() => setTab("installed")}
                  onOpenConnectors={openConnectorsTab}
                />
              </div>
            )}

            {tab === "installed" && (
              <div className="content">
                <div className="eyebrow">INSTALLED EXTENSIONS</div>
                <h1>追加済みの Skills・MCP Providers</h1>
                <p className="lead">
                  有効化・無効化・更新・ロールバック・失効と AI-03 Connectors 接続状態を一元管理します。
                </p>
                <AuthSessionBar
                  session={session}
                  busy={authBusy}
                  onLogin={handleLogin}
                  onLogout={handleLogout}
                  onRefresh={refreshSession}
                />
                {authError && <div className="banner danger">{authError}</div>}
                <InstalledExtensionsPanel
                  apiFetch={apiFetch}
                  authenticated={Boolean(session?.authenticated)}
                  onOpenConnectors={openConnectorsTab}
                  onOpenMarketplace={() => setTab("marketplace")}
                />
              </div>
            )}
          </Suspense>
        )}
      </main>
    </div>
  );
}
