import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  createClientRequest,
  createClientRequestWithStatus,
  type SessionInfo,
} from "./api/client";
import AuthSessionBar from "./components/AuthSessionBar";
import InstalledExtensionsPanel from "./components/InstalledExtensionsPanel";
import MarketplacePanel from "./components/MarketplacePanel";
import ConsoleView, { type SubTab } from "./ConsoleView";
import MultimodalView from "./MultimodalView";

type AppTab = "console" | "marketplace" | "installed" | "multimodal";

export default function App() {
  const [tab, setTab] = useState<AppTab>("console");
  const [requestedConsoleSubTab, setRequestedConsoleSubTab] = useState<{ tab: SubTab; seq: number } | null>(null);

  const [session, setSession] = useState<SessionInfo | null>(null);
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const csrfRef = useRef<string | null>(null);

  const handleUnauthorized = useCallback(() => {
    csrfRef.current = null;
    setSession(null);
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
    if (tab === "marketplace" || tab === "installed") {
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
    } catch {
      // ignore 401
    } finally {
      csrfRef.current = null;
      setSession(null);
      setAuthBusy(false);
    }
  }

  function openConnectorsTab() {
    setRequestedConsoleSubTab((prev) => ({ tab: "connectors", seq: (prev?.seq ?? 0) + 1 }));
    setTab("console");
  }

  const sectionLabel =
    tab === "console"
      ? "ワークスペース"
      : tab === "multimodal"
        ? "文書"
        : "拡張機能";
  const breadcrumbLabel =
    tab === "console"
      ? "Control Console"
      : tab === "marketplace"
        ? "Marketplace"
        : tab === "installed"
          ? "追加済み"
          : "Multimodal Ingestion";
  const pillLabel =
    tab === "console"
      ? "Control Plane /v1"
      : tab === "marketplace"
        ? "Sentinel Proxy + 検疫"
        : tab === "installed"
          ? "Lifecycle / MCP Registry"
          : "Quarantine → Verified";

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="logo">
          <span className="logo-mark">✦</span>
          <span>
            aiagent<span className="logo-muted">.md</span>
          </span>
        </div>
        <div className="section-label">ワークスペース</div>
        <button
          type="button"
          className={tab === "console" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("console")}
        >
          <span>▦</span> Control Console
        </button>
        <div className="section-label second-label">拡張機能</div>
        <button
          type="button"
          className={tab === "marketplace" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("marketplace")}
        >
          <span>◈</span> Marketplace
        </button>
        <button
          type="button"
          className={tab === "installed" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("installed")}
        >
          <span>▤</span> 追加済み
        </button>
        <div className="section-label second-label">文書</div>
        <button
          type="button"
          className={tab === "multimodal" ? "nav-item active nav-btn" : "nav-item muted nav-btn"}
          onClick={() => setTab("multimodal")}
        >
          <span>▧</span> Multimodal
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
            <ConsoleView requestedSubTab={requestedConsoleSubTab} />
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
            <MultimodalView />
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
      </main>
    </div>
  );
}
