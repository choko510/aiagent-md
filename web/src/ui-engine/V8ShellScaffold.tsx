import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import validTravelFixture from "../../../ui-shared/fixtures/ir-v1/valid_travel_itinerary_widget.json";
import validUsageFixture from "../../../ui-shared/fixtures/ir-v1/valid_usage_dashboard.json";
import spacesTravelFixture from "../../../ui-shared/fixtures/v8/spaces_v8_travel.json";
import SafeMarkdown from "../components/SafeMarkdown";
import {
  beginSafeStartSession,
  isEmergencyResetShortcut,
  markSafeStartHealthy,
  performEmergencyReset,
  persistBuiltInThemeSelection,
  tryApplyCandidateTheme,
  type SafeStartSession,
} from "./safeStart";
import SurfaceRenderer from "./SurfaceRenderer";
import {
  BUILTIN_THEME_LIST,
  readSystemAccessibilityPreferences,
  resolveActiveTheme,
  themeToCssVars,
  V8_MOTION_TOKENS,
} from "./themes";
import TrustedShell, { type TrustedApprovalItem } from "./TrustedShell";
import type { ActionIntentV1 } from "./types";
import "./v8.css";

type RightTabId = "threads" | "notes" | "artifacts" | "runs";
type ActivityFilter = "all" | "running" | "watch" | "approval" | "unknown";
type SurfaceShowcaseMode = "all" | "usage" | "travel" | "custom";

interface LocalMessage {
  readonly id: string;
  readonly role: "user" | "assistant";
  readonly authorName: string;
  readonly displayTime: string;
  readonly text: string;
}

interface LocalChannel {
  readonly id: string;
  readonly name: string;
  readonly desc: string;
  readonly messages: readonly LocalMessage[];
}

interface LocalSpace {
  readonly id: string;
  readonly name: string;
  readonly icon: string;
  readonly themeVariant: string;
  readonly desc: string;
  readonly channels: readonly LocalChannel[];
  readonly threads: readonly {
    readonly id: string;
    readonly channelId: string;
    readonly name: string;
    readonly originPreview: string;
  }[];
  readonly notes: readonly {
    readonly id: string;
    readonly title: string;
    readonly text: string;
    readonly sourceLabel: string;
  }[];
}

interface LocalHomeChat {
  readonly id: string;
  readonly title: string;
  readonly pinned: boolean;
  readonly archived: boolean;
  readonly linkedSpaceId: string | null;
  readonly messages: readonly LocalMessage[];
}

function buildInitialHomeChats(): LocalHomeChat[] {
  return spacesTravelFixture.home.chats.map((c) => ({
    id: c.id,
    title: c.title,
    pinned: c.pinned,
    archived: c.archived,
    linkedSpaceId: c.linkedSpaceId ?? null,
    messages: c.messages.map((m) => ({
      id: m.id,
      role: m.role === "assistant" ? "assistant" : "user",
      authorName: m.authorName,
      displayTime: m.displayTime,
      text: m.text,
    })),
  }));
}

function buildInitialSpaces(): LocalSpace[] {
  return spacesTravelFixture.spaces.map((sp) => ({
    id: sp.id,
    name: sp.name,
    icon: sp.icon,
    themeVariant: sp.themeVariant,
    desc: sp.desc,
    channels: sp.channels.map((ch) => ({
      id: ch.id,
      name: ch.name,
      desc: ch.desc,
      messages: ch.messages.map((m) => ({
        id: m.id,
        role: m.role === "assistant" ? "assistant" : "user",
        authorName: m.authorName,
        displayTime: m.displayTime,
        text: m.text,
      })),
    })),
    threads: sp.threads.map((th) => ({
      id: th.id,
      channelId: th.channelId,
      name: th.name,
      originPreview: th.originPreview,
    })),
    notes: sp.notes.map((n) => ({
      id: n.id,
      title: n.title,
      text: n.text,
      sourceLabel: n.sourceLabel,
    })),
  }));
}

function buildInitialApprovals(): TrustedApprovalItem[] {
  return spacesTravelFixture.activityProjections
    .filter((p) => p.kind === "APPROVAL")
    .map((p) => ({
      id: p.id,
      title: p.title,
      toolKey: p.toolKey ?? "connector.unknown",
      riskClass: p.riskClass ?? "external_irreversible",
      requestSha256: p.requestSha256 ?? "0".repeat(64),
      safeSummary: p.safeSummary ?? p.detail,
      status: "WAITING_APPROVAL" as const,
    }));
}

export interface V8ShellScaffoldProps {
  readonly onSwitchToClassic: () => void;
}

export default function V8ShellScaffold({ onSwitchToClassic }: V8ShellScaffoldProps) {
  const a11yPrefs = useMemo(() => readSystemAccessibilityPreferences(), []);
  const [safeSession, setSafeSession] = useState<SafeStartSession>(() =>
    beginSafeStartSession({
      search: typeof window !== "undefined" ? window.location.search : "",
      accessibility: a11yPrefs,
    }),
  );

  // Mark healthy startup once mounted cleanly (when not in ?safe_mode=1)
  useEffect(() => {
    if (!safeSession.safeMode) {
      const nextState = markSafeStartHealthy({
        themeId: safeSession.themeResult.theme.id,
      });
      setSafeSession((prev) => ({ ...prev, state: nextState }));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const [homeChats, setHomeChats] = useState<LocalHomeChat[]>(() => buildInitialHomeChats());
  const [spaces, setSpaces] = useState<LocalSpace[]>(() => buildInitialSpaces());
  const [activeSpaceId, setActiveSpaceId] = useState<string>("home");
  const [activeChatId, setActiveChatId] = useState<string>(
    spacesTravelFixture.home.chats[0]?.id ?? "chat-hokuriku-plan",
  );
  const [activeChannelId, setActiveChannelId] = useState<string>("ch-main");

  const [panelOpen, setPanelOpen] = useState<boolean>(false);
  const [rightTab, setRightTab] = useState<RightTabId>("threads");
  const [mobileNavOpen, setMobileNavOpen] = useState<boolean>(false);

  // Home 200ms hover / 180ms grace flyout state
  const [flyOpen, setFlyOpen] = useState<boolean>(false);
  const [flyPinned, setFlyPinned] = useState<boolean>(false);
  const [flySearch, setFlySearch] = useState<string>("");
  const homeHoverRef = useRef<boolean>(false);
  const flyHoverRef = useRef<boolean>(false);
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const homeBtnRef = useRef<HTMLButtonElement | null>(null);

  // Overlays / Menus / Modals
  const [activityOpen, setActivityOpen] = useState<boolean>(false);
  const [activityFilter, setActivityFilter] = useState<ActivityFilter>("all");
  const [createSpaceOpen, setCreateSpaceOpen] = useState<boolean>(false);
  const [newSpaceName, setNewSpaceName] = useState<string>("");
  const [headerMenuOpen, setHeaderMenuOpen] = useState<boolean>(false);
  const [sandboxOpen, setSandboxOpen] = useState<boolean>(false);

  // Composer + IME composition guard
  const [composerText, setComposerText] = useState<string>("");
  const isComposingRef = useRef<boolean>(false);

  // Trusted Shell states
  const [emergencyStopped, setEmergencyStopped] = useState<boolean>(false);
  const [approvals, setApprovals] = useState<TrustedApprovalItem[]>(() => buildInitialApprovals());

  // SurfaceRenderer showcase + action intent log (Wave 1 read-only/local)
  const [surfaceMode, setSurfaceMode] = useState<SurfaceShowcaseMode>("all");
  const [customIrInput, setCustomIrInput] = useState<string>("");
  const [appliedCustomIr, setAppliedCustomIr] = useState<string | null>(null);
  const [actionLog, setActionLog] = useState<readonly ActionIntentV1[]>([]);

  const clearFlyTimers = useCallback(() => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  useEffect(() => () => clearFlyTimers(), [clearFlyTimers]);

  const handleEmergencyReset = useCallback(() => {
    const reset = performEmergencyReset({ accessibility: a11yPrefs });
    setSafeSession(reset);
    setAppliedCustomIr(null);
    setEmergencyStopped(false);
  }, [a11yPrefs]);

  // Global keyboard shortcuts: Escape closes overlays & Ctrl+Alt+Shift+R triggers emergency reset
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isEmergencyResetShortcut(e)) {
        e.preventDefault();
        handleEmergencyReset();
        return;
      }
      if (e.key === "Escape") {
        const activeInsideFlyout =
          typeof document !== "undefined" &&
          document.activeElement?.closest('[data-testid="v8-home-flyout"]') !== null;
        setFlyOpen(false);
        setFlyPinned(false);
        setActivityOpen(false);
        setCreateSpaceOpen(false);
        setHeaderMenuOpen(false);
        setSandboxOpen(false);
        setMobileNavOpen(false);
        if (activeInsideFlyout) {
          homeBtnRef.current?.focus();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [handleEmergencyReset]);

  const scheduleFlyOpen = () => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    if (!flyOpen && openTimerRef.current === null) {
      openTimerRef.current = window.setTimeout(() => {
        openTimerRef.current = null;
        if (homeHoverRef.current) {
          setFlyOpen(true);
        }
      }, V8_MOTION_TOKENS.homeHoverOpenDelayMs);
    }
  };

  const scheduleFlyClose = () => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (!flyPinned && closeTimerRef.current === null) {
      closeTimerRef.current = window.setTimeout(() => {
        closeTimerRef.current = null;
        if (!homeHoverRef.current && !flyHoverRef.current) {
          setFlyOpen(false);
        }
      }, V8_MOTION_TOKENS.homeHoverLeaveGraceMs);
    }
  };

  const handleSelectBuiltInTheme = (themeId: string) => {
    const nextState = persistBuiltInThemeSelection(themeId);
    const themeResult = resolveActiveTheme({
      builtInId: nextState.activeThemeId,
      accessibility: a11yPrefs,
    });
    setSafeSession((prev) => ({
      ...prev,
      safeMode: false,
      state: nextState,
      themeResult,
      recoveryBanner: null,
    }));
  };

  const handleCycleTheme = () => {
    const idx = BUILTIN_THEME_LIST.findIndex((t) => t.id === safeSession.themeResult.theme.id);
    const next = BUILTIN_THEME_LIST[(idx + 1) % BUILTIN_THEME_LIST.length];
    if (next) {
      handleSelectBuiltInTheme(next.id);
    }
  };

  const handleTryCandidateTheme = (rawJson: string) => {
    const res = tryApplyCandidateTheme({
      rawOrObj: rawJson,
      accessibility: a11yPrefs,
    });
    setSafeSession((prev) => ({
      ...prev,
      reason: res.accepted ? "normal" : "theme_recovered",
      state: res.state,
      themeResult: res.themeResult,
      recoveryBanner: res.accepted
        ? null
        : `候補テーマを拒否・隔離しました (${res.themeResult.rejectedCandidate?.code ?? "THEME_INVALID"}): ${res.themeResult.theme.name} へ復旧済み。`,
    }));
  };

  const handleActionIntent = useCallback((intent: ActionIntentV1) => {
    setActionLog((prev) => [intent, ...prev].slice(0, 12));
  }, []);

  const activeSpace = spaces.find((s) => s.id === activeSpaceId) ?? null;
  const activeChannel =
    activeSpace?.channels.find((c) => c.id === activeChannelId) ?? activeSpace?.channels[0] ?? null;
  const activeHomeChat = homeChats.find((c) => c.id === activeChatId) ?? homeChats[0] ?? null;

  const visibleMessages: readonly LocalMessage[] =
    activeSpaceId === "home"
      ? (activeHomeChat?.messages ?? [])
      : (activeChannel?.messages ?? []);

  const submitComposerMessage = () => {
    const trimmed = composerText.trim();
    if (!trimmed) return;
    setComposerText("");
    const nowTime = new Date().toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" });
    const userMsg: LocalMessage = {
      id: `msg-u-${Date.now()}`,
      role: "user",
      authorName: "あなた",
      displayTime: nowTime,
      text: trimmed,
    };
    const aiMsg: LocalMessage = {
      id: `msg-a-${Date.now() + 1}`,
      role: "assistant",
      authorName: "aiagent",
      displayTime: nowTime,
      text: "（WAVE1_SCAFFOLD_PROJECTION）入力を受信しました。ライブ LLM / ツール実行は Wave 2 で接続されます。",
    };

    if (activeSpaceId === "home" && activeHomeChat) {
      setHomeChats((prev) =>
        prev.map((c) =>
          c.id === activeHomeChat.id ? { ...c, messages: [...c.messages, userMsg, aiMsg] } : c,
        ),
      );
    } else if (activeSpace && activeChannel) {
      setSpaces((prev) =>
        prev.map((sp) =>
          sp.id !== activeSpace.id
            ? sp
            : {
                ...sp,
                channels: sp.channels.map((ch) =>
                  ch.id !== activeChannel.id
                    ? ch
                    : { ...ch, messages: [...ch.messages, userMsg, aiMsg] },
                ),
              },
        ),
      );
    }
  };

  const handleCreateSpace = () => {
    const trimmed = newSpaceName.trim();
    if (!trimmed) return;
    const newId = `space-local-${Date.now()}`;
    const newSpace: LocalSpace = {
      id: newId,
      name: trimmed,
      icon: "code",
      themeVariant: "default",
      desc: "ローカル作成スペース (WAVE1_SCAFFOLD_PROJECTION)",
      channels: [
        {
          id: "ch-main",
          name: "メイン",
          desc: `${trimmed} のメインチャンネル`,
          messages: [],
        },
      ],
      threads: [],
      notes: [],
    };
    setSpaces((prev) => [...prev, newSpace]);
    setNewSpaceName("");
    setCreateSpaceOpen(false);
    setActiveSpaceId(newId);
    setActiveChannelId("ch-main");
  };

  const themeVars = useMemo(
    () => themeToCssVars(safeSession.themeResult.theme, safeSession.themeResult.componentTokens),
    [safeSession.themeResult],
  );

  const flyVisible = flyOpen || flyPinned;
  const filteredHomeChats = homeChats.filter(
    (c) => !c.archived && (!flySearch.trim() || c.title.toLowerCase().includes(flySearch.trim().toLowerCase())),
  );

  const pendingApprovalsCount = approvals.filter((a) => a.status === "WAITING_APPROVAL").length;
  const filteredActivities = spacesTravelFixture.activityProjections.filter((item) =>
    activityFilter === "all" ? true : item.uiStatus === activityFilter,
  );

  const appClasses = [
    "v8-app",
    activeSpaceId === "home" ? "is-home" : "is-space",
    panelOpen ? "panel-open" : "panel-closed",
    mobileNavOpen ? "nav-open" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const rightTabs: ReadonlyArray<{ id: RightTabId; label: string }> = [
    { id: "threads", label: "スレッド" },
    { id: "notes", label: "メモ" },
    { id: "artifacts", label: "成果物" },
    { id: "runs", label: "実行" },
  ];

  return (
    <div
      id="v8-app"
      className={appClasses}
      style={themeVars as React.CSSProperties}
      data-testid="v8-shell-root"
      data-theme-id={safeSession.themeResult.theme.id}
      data-theme-base={safeSession.themeResult.theme.base}
      data-safe-mode={safeSession.safeMode ? "true" : "false"}
    >
      {mobileNavOpen && (
        <div
          className="v8-mobile-backdrop"
          aria-hidden="true"
          onClick={() => setMobileNavOpen(false)}
        />
      )}

      {/* Left Vertical Rail */}
      <nav
        id="v8-rail"
        className="v8-rail"
        aria-label="スペースナビゲーション"
        data-testid="v8-rail"
      >
        <button
          ref={homeBtnRef}
          type="button"
          className={`v8-space-btn v8-space-home ${activeSpaceId === "home" && !activityOpen ? "active" : ""}`}
          data-testid="v8-rail-home"
          data-space="home"
          aria-label="ホーム"
          aria-current={activeSpaceId === "home" && !activityOpen ? "page" : undefined}
          onMouseEnter={() => {
            homeHoverRef.current = true;
            scheduleFlyOpen();
          }}
          onMouseLeave={() => {
            homeHoverRef.current = false;
            scheduleFlyClose();
          }}
          onClick={() => {
            setActivityOpen(false);
            if (activeSpaceId !== "home") {
              setActiveSpaceId("home");
              setPanelOpen(false);
              setFlyOpen(false);
            } else {
              const next = !flyVisible;
              setFlyOpen(next);
              setFlyPinned(next);
            }
          }}
        >
          H
        </button>

        <button
          type="button"
          className={`v8-space-btn ${activityOpen ? "active" : ""}`}
          data-testid="v8-rail-activity"
          aria-label={`アクティビティ (承認待ち ${pendingApprovalsCount}件)`}
          aria-pressed={activityOpen}
          onClick={() => setActivityOpen((o) => !o)}
        >
          ACT
          {pendingApprovalsCount > 0 && (
            <span className="v8-rail-badge" aria-hidden="true">
              {pendingApprovalsCount}
            </span>
          )}
        </button>

        <hr className="v8-rail-sep" />

        {spaces.map((sp) => (
          <button
            key={sp.id}
            type="button"
            className={`v8-space-btn ${sp.themeVariant === "travel" ? "is-travel" : ""} ${
              activeSpaceId === sp.id && !activityOpen ? "active" : ""
            }`}
            data-testid={`v8-rail-space-${sp.id}`}
            data-space={sp.id}
            aria-label={sp.name}
            aria-current={activeSpaceId === sp.id && !activityOpen ? "page" : undefined}
            onClick={() => {
              setActivityOpen(false);
              setFlyOpen(false);
              setFlyPinned(false);
              setActiveSpaceId(sp.id);
              setActiveChannelId(sp.channels[0]?.id ?? "ch-main");
            }}
          >
            {sp.icon === "plane" ? "旅" : "</>"}
          </button>
        ))}

        <button
          type="button"
          className="v8-space-btn v8-space-add"
          data-testid="v8-rail-create"
          aria-label="新しいスペースを作成"
          onClick={() => setCreateSpaceOpen(true)}
        >
          +
        </button>

        <div className="v8-rail-spacer" />

        <button
          type="button"
          className="v8-rail-util"
          data-testid="v8-rail-theme-cycle"
          aria-label={`テーマ切替 (現在: ${safeSession.themeResult.theme.name})`}
          title={`テーマ切替 (${safeSession.themeResult.theme.name})`}
          onClick={handleCycleTheme}
        >
          {safeSession.themeResult.theme.base === "light"
            ? "☀"
            : safeSession.themeResult.theme.base === "oled"
              ? "●"
              : safeSession.themeResult.theme.base === "high_contrast"
                ? "◐"
                : "☾"}
        </button>

        <button
          type="button"
          className="v8-rail-util"
          data-testid="v8-rail-sandbox"
          aria-label="IR / Theme 検証サンドボックス"
          title="IR / Theme 検証"
          onClick={() => setSandboxOpen(true)}
        >
          ⚙
        </button>

        <div className="v8-profile-dot" aria-label="プロフィール E" title="Wave 1 User">
          E
        </div>
      </nav>

      {/* Home 200ms Hover Overlay Flyout (zero main width shift) */}
      <aside
        id="v8-home-flyout"
        className={`v8-home-flyout ${flyVisible ? "open" : ""}`}
        aria-label="ホーム会話履歴"
        aria-hidden={!flyVisible}
        inert={!flyVisible ? true : undefined}
        data-testid="v8-home-flyout"
        onMouseEnter={() => {
          flyHoverRef.current = true;
          clearFlyTimers();
        }}
        onMouseLeave={() => {
          flyHoverRef.current = false;
          scheduleFlyClose();
        }}
      >
        <div className="v8-flyout-head">
          <strong>ホーム会話</strong>
          <button
            type="button"
            className="v8-icon-btn"
            aria-label="ホーム履歴を閉じる"
            onClick={() => {
              setFlyOpen(false);
              setFlyPinned(false);
              homeBtnRef.current?.focus();
            }}
          >
            ✕
          </button>
        </div>
        <input
          type="search"
          className="v8-flyout-search"
          placeholder="会話を検索..."
          aria-label="ホーム会話を検索"
          data-testid="v8-flyout-search"
          value={flySearch}
          onChange={(e) => setFlySearch(e.target.value)}
        />
        <div className="v8-flyout-list">
          {filteredHomeChats.map((chat) => (
            <button
              key={chat.id}
              type="button"
              className={`v8-flyout-row ${activeSpaceId === "home" && activeChatId === chat.id ? "active" : ""}`}
              data-testid={`v8-flyout-chat-${chat.id}`}
              onClick={() => {
                setActiveSpaceId("home");
                setActiveChatId(chat.id);
                setFlyOpen(false);
                setFlyPinned(false);
                setMobileNavOpen(false);
              }}
            >
              <span>{chat.title}</span>
              {chat.pinned && <span className="v8-flyout-pin">PIN</span>}
            </button>
          ))}
        </div>
      </aside>

      {/* Discord-style Channel List when Space is active (or inside mobile drawer) */}
      {activeSpace && (
        <nav
          id="v8-channels"
          className="v8-channels"
          aria-label="チャンネル一覧"
          data-testid="v8-channels"
        >
          <div className="v8-chan-top">
            <strong className="v8-chan-space-name">{activeSpace.name}</strong>
            <button
              type="button"
              id="v8-close-nav"
              className="v8-mobile-only v8-icon-btn"
              data-testid="v8-close-nav"
              aria-label="戻る"
              onClick={() => setMobileNavOpen(false)}
            >
              ← 戻る
            </button>
          </div>
          <div className="v8-chan-body">
            <div className="v8-chan-group">テキストチャンネル</div>
            {activeSpace.channels.map((ch) => {
              const selected = activeChannel?.id === ch.id;
              return (
                <button
                  key={ch.id}
                  type="button"
                  className={`v8-chan-row ${selected ? "selected" : ""}`}
                  data-testid={`v8-channel-${ch.id}`}
                  aria-current={selected ? "page" : undefined}
                  onClick={() => {
                    setActiveChannelId(ch.id);
                    setMobileNavOpen(false);
                  }}
                >
                  # {ch.name}
                </button>
              );
            })}
          </div>
        </nav>
      )}

      {/* Mobile Drawer Home Channels Fallback when Home is active & drawer open */}
      {!activeSpace && mobileNavOpen && (
        <nav
          id="v8-channels"
          className="v8-channels"
          aria-label="ホーム会話一覧"
          data-testid="v8-channels-home-mobile"
        >
          <div className="v8-chan-top">
            <strong className="v8-chan-space-name">ホーム</strong>
            <button
              type="button"
              id="v8-close-nav"
              className="v8-icon-btn"
              data-testid="v8-close-nav"
              aria-label="戻る"
              onClick={() => setMobileNavOpen(false)}
            >
              ← 戻る
            </button>
          </div>
          <div className="v8-chan-body">
            <div className="v8-chan-group">最近の会話</div>
            {homeChats
              .filter((c) => !c.archived)
              .map((chat) => (
                <button
                  key={chat.id}
                  type="button"
                  className={`v8-chan-row ${activeChatId === chat.id ? "selected" : ""}`}
                  onClick={() => {
                    setActiveChatId(chat.id);
                    setMobileNavOpen(false);
                  }}
                >
                  {chat.title}
                </button>
              ))}
          </div>
        </nav>
      )}

      {/* Main Column */}
      <main id="v8-main" className="v8-main" data-testid="v8-main">
        {/* Non-overridable Trusted Shell Chrome */}
        <TrustedShell
          activeTheme={safeSession.themeResult.theme}
          safeMode={safeSession.safeMode}
          safeStartState={safeSession.state}
          recoveryBanner={safeSession.recoveryBanner}
          emergencyStopped={emergencyStopped}
          approvals={approvals}
          onSelectBuiltInTheme={handleSelectBuiltInTheme}
          onTryCandidateTheme={handleTryCandidateTheme}
          onEmergencyStopToggle={() => setEmergencyStopped((s) => !s)}
          onEmergencyReset={handleEmergencyReset}
          onMockApprovalDecision={(id, approve) => {
            setApprovals((prev) =>
              prev.map((a) =>
                a.id !== id
                  ? a
                  : { ...a, status: approve ? "MOCK_APPROVED" : "MOCK_REJECTED" },
              ),
            );
          }}
          onOpenSandboxDialog={() => setSandboxOpen(true)}
          onSwitchToClassic={onSwitchToClassic}
        />

        <header className="v8-header">
          <button
            type="button"
            id="v8-mobile-nav-toggle"
            className="v8-mobile-only v8-pill-btn"
            data-testid="v8-mobile-nav-toggle"
            aria-label="ナビゲーションを開く"
            aria-expanded={mobileNavOpen}
            onClick={() => setMobileNavOpen((o) => !o)}
          >
            ☰ メニュー
          </button>

          <div className="v8-head-title">
            <strong data-testid="v8-header-title">
              {activeSpace && activeChannel
                ? `${activeSpace.name} / #${activeChannel.name}`
                : activeHomeChat?.title ?? "ホーム"}
            </strong>
            <small>
              {activeSpace && activeChannel
                ? activeChannel.desc
                : spacesTravelFixture.disclaimer}
            </small>
          </div>

          <div className="v8-header-actions">
            <div className="v8-menu-wrap">
              <button
                type="button"
                className="v8-pill-btn"
                data-testid="v8-header-menu-btn"
                aria-haspopup="menu"
                aria-expanded={headerMenuOpen}
                onClick={() => setHeaderMenuOpen((o) => !o)}
              >
                メニュー ▾
              </button>
              {headerMenuOpen && (
                <div
                  className="v8-menu"
                  role="menu"
                  aria-label="ワークスペースメニュー"
                  data-testid="v8-header-menu"
                >
                  {BUILTIN_THEME_LIST.map((t) => (
                    <button
                      key={t.id}
                      type="button"
                      role="menuitem"
                      className="v8-menu-item"
                      onClick={() => {
                        handleSelectBuiltInTheme(t.id);
                        setHeaderMenuOpen(false);
                      }}
                    >
                      テーマ: {t.name}
                    </button>
                  ))}
                  <button
                    type="button"
                    role="menuitem"
                    className="v8-menu-item"
                    onClick={() => {
                      setSandboxOpen(true);
                      setHeaderMenuOpen(false);
                    }}
                  >
                    IR / Theme 検証を開く
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className="v8-menu-item"
                    onClick={onSwitchToClassic}
                  >
                    Classic Console へ切替
                  </button>
                </div>
              )}
            </div>

            <button
              type="button"
              id="v8-panel-toggle"
              className={`v8-pill-btn ${panelOpen ? "on" : ""}`}
              data-testid="v8-panel-toggle"
              aria-expanded={panelOpen}
              aria-controls="v8-side-panel"
              onClick={() => setPanelOpen((o) => !o)}
            >
              補助パネル
            </button>
          </div>
        </header>

        <div className="v8-feed" data-testid="v8-feed">
          <div className="v8-feed-inner">
            <div className="v8-messages" data-testid="v8-messages">
              {visibleMessages.length === 0 ? (
                <div className="v8-empty-state">
                  まだメッセージはありません。下の入力欄からテスト送信できます。
                </div>
              ) : (
                visibleMessages.map((msg) => (
                  <article key={msg.id} className="v8-msg">
                    <div className={`v8-avatar ${msg.role === "assistant" ? "ai" : ""}`} aria-hidden="true">
                      {msg.role === "assistant" ? "AI" : "あ"}
                    </div>
                    <div className="v8-msg-body">
                      <div className="v8-msg-author">
                        <span>{msg.authorName}</span>
                        {msg.role === "assistant" && <span className="v8-bot-tag">APP</span>}
                        <time>{msg.displayTime}</time>
                      </div>
                      <SafeMarkdown text={msg.text} />
                    </div>
                  </article>
                ))
              )}
            </div>

            {/* Declarative IR v1 Surface Showcase */}
            <section
              className="v8-surface-showcase"
              aria-label="宣言型 UI サーフェス (IR v1)"
              data-testid="v8-surface-showcase"
            >
              <div className="v8-showcase-head">
                <div>
                  <strong>宣言型 UI サーフェス (Canonical IR v1)</strong>
                  <span className="v8-mock-pill">WAVE1_SCAFFOLD_PROJECTION · 外部副作用無効</span>
                </div>
                <div className="v8-showcase-tabs" role="group" aria-label="表示サーフェス切替">
                  <button
                    type="button"
                    className={`v8-pill-btn ${surfaceMode === "all" ? "on" : ""}`}
                    data-testid="v8-surface-mode-all"
                    onClick={() => setSurfaceMode("all")}
                  >
                    全19コンポーネント (両方)
                  </button>
                  <button
                    type="button"
                    className={`v8-pill-btn ${surfaceMode === "usage" ? "on" : ""}`}
                    data-testid="v8-surface-mode-usage"
                    onClick={() => setSurfaceMode("usage")}
                  >
                    Usage Dashboard
                  </button>
                  <button
                    type="button"
                    className={`v8-pill-btn ${surfaceMode === "travel" ? "on" : ""}`}
                    data-testid="v8-surface-mode-travel"
                    onClick={() => setSurfaceMode("travel")}
                  >
                    Travel Itinerary
                  </button>
                  {appliedCustomIr !== null && (
                    <button
                      type="button"
                      className={`v8-pill-btn ${surfaceMode === "custom" ? "on" : ""}`}
                      data-testid="v8-surface-mode-custom"
                      onClick={() => setSurfaceMode("custom")}
                    >
                      Custom / Adversarial
                    </button>
                  )}
                </div>
              </div>

              {(surfaceMode === "all" || surfaceMode === "usage") && (
                <div className="v8-surface-slot">
                  <SurfaceRenderer
                    rawSurface={validUsageFixture as unknown as Record<string, unknown>}
                    safeMode={safeSession.safeMode}
                    onActionIntent={handleActionIntent}
                    testId="v8-surface-usage"
                  />
                </div>
              )}

              {(surfaceMode === "all" || surfaceMode === "travel") && (
                <div className="v8-surface-slot">
                  <SurfaceRenderer
                    rawSurface={validTravelFixture as unknown as Record<string, unknown>}
                    safeMode={safeSession.safeMode}
                    onActionIntent={handleActionIntent}
                    testId="v8-surface-travel"
                  />
                </div>
              )}

              {surfaceMode === "custom" && appliedCustomIr !== null && (
                <div className="v8-surface-slot">
                  <SurfaceRenderer
                    rawSurface={appliedCustomIr}
                    safeMode={safeSession.safeMode}
                    onActionIntent={handleActionIntent}
                    testId="v8-surface-custom"
                  />
                </div>
              )}

              {actionLog.length > 0 && (
                <div className="v8-action-log" data-testid="v8-action-intent-log">
                  <strong>ActionIntentV1 (Wave 1 ローカル投影のみ):</strong>{" "}
                  <code>{`${actionLog[0].kind} / ${actionLog[0].actionId}`}</code>
                </div>
              )}
            </section>
          </div>
        </div>

        {/* IME-Guarded Composer */}
        <div className="v8-composer-wrap">
          <div className="v8-composer">
            <textarea
              id="v8-composer-input"
              data-testid="v8-composer-input"
              aria-label="メッセージ入力"
              placeholder="メッセージを入力 (Enterで送信 / Shift+Enterで改行 / IME変換中Enterは無効)"
              rows={2}
              value={composerText}
              onCompositionStart={() => {
                isComposingRef.current = true;
              }}
              onCompositionEnd={() => {
                isComposingRef.current = false;
              }}
              onChange={(e) => setComposerText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  if (
                    isComposingRef.current ||
                    e.nativeEvent.isComposing ||
                    e.keyCode === 229
                  ) {
                    return;
                  }
                  if (!e.shiftKey) {
                    e.preventDefault();
                    submitComposerMessage();
                  }
                }
              }}
            />
            <div className="v8-composer-row">
              <span className="v8-composer-hint">
                Wave 1 Scaffold · ローカル投影のみ (Ctrl+Alt+Shift+R で緊急リセット)
              </span>
              <button
                type="button"
                className="v8-send-btn"
                data-testid="v8-composer-send"
                disabled={!composerText.trim()}
                onClick={submitComposerMessage}
              >
                送信
              </button>
            </div>
          </div>
        </div>
      </main>

      {/* Collapsible 4-tab Right Panel (Wave 0 ARIA tablist/tab/tabpanel & aside aria-label fixed) */}
      <aside
        id="v8-side-panel"
        className={`v8-side ${panelOpen ? "open" : ""}`}
        aria-label="ワークスペース補助パネル"
        aria-hidden={!panelOpen}
        inert={!panelOpen ? true : undefined}
        data-testid="v8-side-panel"
      >
        <div className="v8-side-top">
          <strong>ワークスペース補助</strong>
          <button
            type="button"
            id="v8-close-panel"
            className="v8-icon-btn"
            data-testid="v8-close-panel"
            aria-label="補助パネルを閉じる"
            onClick={() => setPanelOpen(false)}
          >
            ✕
          </button>
        </div>

        <div
          className="v8-side-tabs"
          role="tablist"
          aria-label="補助パネルタブ"
        >
          {rightTabs.map((tab, idx) => {
            const selected = rightTab === tab.id;
            return (
              <button
                key={tab.id}
                id={`v8-side-tab-${tab.id}`}
                type="button"
                role="tab"
                aria-selected={selected}
                aria-controls={`v8-side-tabpanel-${tab.id}`}
                tabIndex={selected ? 0 : -1}
                className={`v8-side-tab ${selected ? "active" : ""}`}
                data-testid={`v8-side-tab-${tab.id}`}
                onClick={() => setRightTab(tab.id)}
                onKeyDown={(e) => {
                  if (e.key === "ArrowRight") {
                    e.preventDefault();
                    const next = rightTabs[(idx + 1) % rightTabs.length];
                    if (next) setRightTab(next.id);
                  } else if (e.key === "ArrowLeft") {
                    e.preventDefault();
                    const prev = rightTabs[(idx - 1 + rightTabs.length) % rightTabs.length];
                    if (prev) setRightTab(prev.id);
                  }
                }}
              >
                {tab.label}
              </button>
            );
          })}
        </div>

        <div
          id={`v8-side-tabpanel-${rightTab}`}
          role="tabpanel"
          aria-labelledby={`v8-side-tab-${rightTab}`}
          className="v8-side-content"
          data-testid="v8-side-content"
        >
          {rightTab === "threads" && (
            <div className="v8-side-list">
              {(activeSpace?.threads ?? []).length === 0 ? (
                <p className="v8-muted">このスペースのスレッドはありません。</p>
              ) : (
                activeSpace?.threads.map((th) => (
                  <div key={th.id} className="v8-side-card">
                    <strong>{th.name}</strong>
                    <p>{th.originPreview}</p>
                  </div>
                ))
              )}
            </div>
          )}

          {rightTab === "notes" && (
            <div className="v8-side-list">
              {(activeSpace?.notes ?? []).length === 0 ? (
                <p className="v8-muted">メモはまだありません。</p>
              ) : (
                activeSpace?.notes.map((note) => (
                  <div key={note.id} className="v8-side-card">
                    <strong>{note.title}</strong>
                    <p>{note.text}</p>
                    <small>{note.sourceLabel}</small>
                  </div>
                ))
              )}
            </div>
          )}

          {rightTab === "artifacts" && (
            <div className="v8-side-list">
              {spacesTravelFixture.artifacts.map((art) => (
                <div key={art.id} className="v8-side-card">
                  <strong>{art.fileName}</strong>
                  <p>{art.verificationStatus}</p>
                  <SafeMarkdown text={art.previewText} />
                </div>
              ))}
            </div>
          )}

          {rightTab === "runs" && (
            <div className="v8-side-list">
              {spacesTravelFixture.activityProjections.map((act) => (
                <div key={act.id} className="v8-side-card">
                  <div className="v8-side-card-head">
                    <strong>{act.title}</strong>
                    <span className="v8-ir-badge v8-ir-badge-info">{act.backendState}</span>
                  </div>
                  <p>{act.detail}</p>
                </div>
              ))}
            </div>
          )}
        </div>
      </aside>

      {/* Activity Overlay Dialog */}
      {activityOpen && (
        <div className="v8-dialog-backdrop" onClick={() => setActivityOpen(false)}>
          <div
            className="v8-dialog v8-dialog-wide"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-activity-title"
            data-testid="v8-activity-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-activity-title">アクティビティ・実行一覧 (WAVE1_SCAFFOLD_PROJECTION)</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="アクティビティを閉じる"
                onClick={() => setActivityOpen(false)}
              >
                ✕
              </button>
            </div>
            <div className="v8-filter-row">
              {(["all", "running", "watch", "approval", "unknown"] as const).map((f) => (
                <button
                  key={f}
                  type="button"
                  className={`v8-pill-btn ${activityFilter === f ? "on" : ""}`}
                  onClick={() => setActivityFilter(f)}
                >
                  {f}
                </button>
              ))}
            </div>
            <div className="v8-activity-list">
              {filteredActivities.map((item) => (
                <div key={item.id} className="v8-side-card">
                  <div className="v8-side-card-head">
                    <strong>{item.title}</strong>
                    <span className="v8-ir-badge v8-ir-badge-warning">{item.backendState}</span>
                  </div>
                  <p>{item.detail}</p>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* Create Space Dialog */}
      {createSpaceOpen && (
        <div className="v8-dialog-backdrop" onClick={() => setCreateSpaceOpen(false)}>
          <div
            className="v8-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-create-space-title"
            data-testid="v8-create-space-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-create-space-title">新規スペース作成 (ローカル投影)</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="作成ダイアログを閉じる"
                onClick={() => setCreateSpaceOpen(false)}
              >
                ✕
              </button>
            </div>
            <label className="v8-ir-field">
              <span className="v8-ir-field-label">スペース名</span>
              <input
                type="text"
                className="v8-ir-input"
                value={newSpaceName}
                placeholder="例: UI品質検証"
                onChange={(e) => setNewSpaceName(e.target.value)}
              />
            </label>
            <div className="v8-dialog-foot">
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                disabled={!newSpaceName.trim()}
                onClick={handleCreateSpace}
              >
                作成
              </button>
            </div>
          </div>
        </div>
      )}

      {/* IR / Theme Security Sandbox Dialog */}
      {sandboxOpen && (
        <div className="v8-dialog-backdrop" onClick={() => setSandboxOpen(false)}>
          <div
            className="v8-dialog v8-dialog-wide"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-sandbox-title"
            data-testid="v8-sandbox-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-sandbox-title">IR / Theme セキュリティ検証サンドボックス</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="サンドボックスを閉じる"
                onClick={() => setSandboxOpen(false)}
              >
                ✕
              </button>
            </div>
            <p className="v8-dialog-desc">
              不正な IR JSON や低コントラスト/Stop隠蔽テーマを入力しても、SurfaceRenderer と Safe-Start が拒否・隔離し、Trusted Shell の保護ボタンは維持されます。
            </p>
            <label className="v8-ir-field">
              <span className="v8-ir-field-label">テスト用 Surface IR JSON</span>
              <textarea
                className="v8-ir-input"
                rows={4}
                placeholder='{"schemaVersion": 1, "catalog": "aiagent.basic.v1", ...}'
                value={customIrInput}
                data-testid="v8-sandbox-ir-input"
                onChange={(e) => setCustomIrInput(e.target.value)}
              />
            </label>
            <div className="v8-dialog-foot">
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                data-testid="v8-sandbox-apply-ir-btn"
                onClick={() => {
                  setAppliedCustomIr(customIrInput);
                  setSurfaceMode("custom");
                  setSandboxOpen(false);
                }}
              >
                IR を検証して描画
              </button>
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                data-testid="v8-sandbox-clear-ir-btn"
                onClick={() => {
                  setAppliedCustomIr(null);
                  setSurfaceMode("all");
                  setSandboxOpen(false);
                }}
              >
                標準サーフェスに戻す
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
