import { lazy, Suspense, useEffect, useRef, useState } from "react";
import type { ApiClient, ApiStatusResponse, SessionInfo } from "../api/client";
import type { SubTab } from "../ConsoleView";
import type { ConsoleToolTarget } from "./contracts";

const ConsoleView = lazy(() => import("../ConsoleView"));
const MarketplacePanel = lazy(() => import("../components/MarketplacePanel"));
const InstalledExtensionsPanel = lazy(() => import("../components/InstalledExtensionsPanel"));
const MultimodalView = lazy(() => import("../MultimodalView"));
const SettingsView = lazy(() => import("../components/SettingsView"));

export type ConsoleToolDrawerProps = {
  open: boolean;
  target: ConsoleToolTarget;
  session: SessionInfo | null;
  authBusy: boolean;
  apiFetch: ApiClient;
  apiFetchWithStatus: <T>(path: string, init?: RequestInit) => Promise<ApiStatusResponse<T>>;
  onSelectTarget: (target: ConsoleToolTarget) => void;
  onSharedSessionChange: (next: SessionInfo | null, csrf: string | null) => void;
  onLogin: (token: string) => Promise<boolean>;
  onLogout: () => Promise<void>;
  onRefreshSession: () => Promise<boolean>;
  onClose: () => void;
};

const TOOL_TABS: Array<{ id: ConsoleToolTarget; label: string }> = [
  { id: "tasks", label: "Tasks" },
  { id: "development", label: "Development / ntlint" },
  { id: "browser", label: "Browser" },
  { id: "device", label: "Device" },
  { id: "memory", label: "Memory" },
  { id: "connectors", label: "Connectors" },
  { id: "marketplace", label: "Marketplace" },
  { id: "installed", label: "追加済み" },
  { id: "multimodal", label: "Multimodal" },
  { id: "settings", label: "システム状態" },
];

const CONSOLE_SUBTABS = new Set<ConsoleToolTarget>([
  "tasks",
  "development",
  "browser",
  "device",
  "memory",
  "connectors",
]);

export default function ConsoleToolDrawer({
  open,
  target,
  session,
  authBusy,
  apiFetch,
  apiFetchWithStatus,
  onSelectTarget,
  onSharedSessionChange,
  onLogin,
  onLogout,
  onRefreshSession,
  onClose,
}: ConsoleToolDrawerProps) {
  const [requestedSubTab, setRequestedSubTab] = useState<{ tab: SubTab; seq: number } | null>(null);
  const savedUrlRef = useRef<string | null>(null);
  const authenticatedRef = useRef(Boolean(session?.authenticated));
  authenticatedRef.current = Boolean(session?.authenticated);

  useEffect(() => {
    if (typeof window === "undefined") return;
    if (open) {
      if (savedUrlRef.current === null) {
        savedUrlRef.current = window.location.href;
      }
      return;
    }
    if (savedUrlRef.current !== null) {
      const prevUrl = savedUrlRef.current;
      savedUrlRef.current = null;
      try {
        if (authenticatedRef.current) {
          window.history.replaceState(null, "", prevUrl);
        } else {
          const url = new URL(window.location.href);
          url.searchParams.set("ui", "v8");
          url.searchParams.delete("sub");
          url.searchParams.delete("task");
          url.searchParams.delete("chat");
          url.searchParams.delete("space");
          url.searchParams.delete("channel");
          window.history.replaceState(null, "", url.toString());
        }
      } catch {
        // ignore history restrictions
      }
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    if (CONSOLE_SUBTABS.has(target)) {
      setRequestedSubTab((prev) => ({ tab: target as SubTab, seq: (prev?.seq ?? 0) + 1 }));
    }
  }, [open, target]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  return (
    <div
      className="v8-dialog-backdrop v8-console-drawer-backdrop"
      data-testid="console-tool-drawer-backdrop"
      onClick={onClose}
    >
      <section
        className="v8-console-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="ハーネスツール・コンソール"
        data-testid="console-tool-drawer"
        onClick={(e) => e.stopPropagation()}
      >
        <header className="v8-console-drawer-head">
          <div>
            <strong>Control Console &amp; Harness Tools</strong>
            <span className="v8-muted">
              {session?.authenticated ? ` AUTHENTICATED (${session.userId?.slice(0, 8) ?? "user"})` : " 未認証"}
            </span>
          </div>
          <button
            type="button"
            className="v8-protected-control v8-protected-btn"
            data-testid="console-drawer-close"
            onClick={onClose}
          >
            閉じる
          </button>
        </header>

        <nav className="v8-console-drawer-tabs" aria-label="ツール選択">
          {TOOL_TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`v8-pill-btn ${target === t.id ? "on" : ""}`}
              data-testid={`console-drawer-tab-${t.id}`}
              onClick={() => onSelectTarget(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>

        <div className="v8-console-drawer-body">
          <Suspense
            fallback={
              <div className="v8-side-card">
                <span className="v8-muted">ツールを読み込み中です...</span>
              </div>
            }
          >
            {CONSOLE_SUBTABS.has(target) && (
              <ConsoleView
                requestedSubTab={requestedSubTab}
                sharedSession={session}
                sharedAuthBusy={authBusy}
                onSharedSessionChange={onSharedSessionChange}
              />
            )}

            {target === "marketplace" && (
              <MarketplacePanel
                apiFetch={apiFetch}
                apiFetchWithStatus={apiFetchWithStatus}
                authenticated={Boolean(session?.authenticated)}
                onOpenInstalled={() => onSelectTarget("installed")}
                onOpenConnectors={() => onSelectTarget("connectors")}
              />
            )}

            {target === "installed" && (
              <InstalledExtensionsPanel
                apiFetch={apiFetch}
                authenticated={Boolean(session?.authenticated)}
                onOpenConnectors={() => onSelectTarget("connectors")}
                onOpenMarketplace={() => onSelectTarget("marketplace")}
              />
            )}

            {target === "multimodal" && (
              <MultimodalView sharedSession={session} onSharedSessionChange={onSharedSessionChange} />
            )}

            {target === "settings" && (
              <SettingsView
                session={session}
                authBusy={authBusy}
                apiFetch={apiFetch}
                onLogin={onLogin}
                onLogout={onLogout}
                onRefreshSession={onRefreshSession}
              />
            )}
          </Suspense>
        </div>
      </section>
    </div>
  );
}
