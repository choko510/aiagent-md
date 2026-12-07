import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  createClientRequest,
  createClientRequestWithStatus,
  makeIdempotencyKey,
  type ModelCatalogItem,
  revokeAllObjectUrls,
  type SessionInfo,
} from "../api/client";
import type { ActionIntentV1 } from "../ui-engine/types";
import {
  beginSafeStartSession,
  isEmergencyResetShortcut,
  markSafeStartHealthy,
  performEmergencyReset,
  persistBuiltInThemeSelection,
  type SafeStartSession,
} from "../ui-engine/safeStart";
import {
  BUILTIN_THEME_LIST,
  type BuiltInThemeId,
  DEFAULT_THEME_ID,
  isBuiltInThemeId,
  readSystemAccessibilityPreferences,
  resolveActiveTheme,
  themeToCssVars,
  V8_MOTION_TOKENS,
} from "../ui-engine/themes";
import ActivityCenter from "./ActivityCenter";
import {
  acceptSpaceProposal,
  controlTask,
  createChannel,
  createChat,
  createSpace,
  createSpaceProposal,
  deleteChat,
  dismissSpaceProposal,
  fetchAllowedModels,
  fetchChannelMessages,
  fetchFullTask,
  getActivity,
  listChannels,
  listChats,
  listSpaces,
  postChannelMessage,
  postStudioReply,
  streamChannelMessages,
  updateChat,
} from "./api";
import ChannelSidebar from "./ChannelSidebar";
import ComposerBox from "./ComposerBox";
import { mergeMessagesById } from "./messageMerge";
import type {
  ActiveLocation,
  ApprovalDialogTarget,
  ConsoleToolTarget,
  RightPanelTab,
  UiActiveRunStreamDto,
  UiActivityBadgeCounts,
  UiActivityItem,
  UiChannelDto,
  UiChatDto,
  UiMessageDto,
  UiProposalDto,
  UiSpaceDto,
  UploadAttachmentItem,
} from "./contracts";
import ConsoleToolDrawer from "./ConsoleToolDrawer";
import HomeFlyout from "./HomeFlyout";
import MessageFeed from "./MessageFeed";
import SettingsModal from "./SettingsModal";
import CustomizationStudioModal from "./studio/CustomizationStudioModal";
import type { ApplyStudioThemeResult } from "./studio/componentContracts";
import type { StudioReleaseDto, StudioStateResponse } from "./studio/contracts";
import {
  clearStudioLkgStorage,
  markStudioRenderCompleted,
  reconcileStudioThemeActivation,
} from "./studio/lkgManager";
import {
  disableStudioRelease,
  fetchStudioState,
  generateStudioArtifact,
  listStudioReleases,
  quarantineStudioRelease,
} from "./studio/studioApi";
import TrustedApprovalDialog from "./TrustedApprovalDialog";
import WorkspaceRightPanel from "./WorkspaceRightPanel";
import "../ui-engine/v8.css";
import "./spaces-v8-panel.css";

// Eagerly load UI2-B's spaces-v8.css when present without breaking pre-merge builds.
import.meta.glob("./spaces-v8.css", { eager: true });
import "./spaces-v8-mobile.css";

const UPLOAD_CHUNK_BYTES = 512 * 1024;
const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;

function hexDigest(buffer: ArrayBuffer): string {
  return Array.from(new Uint8Array(buffer))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function readInitialDeepLink(): {
  chatId: string | null;
  spaceId: string | null;
  channelId: string | null;
  taskId: string | null;
} {
  if (typeof window === "undefined") {
    return { chatId: null, spaceId: null, channelId: null, taskId: null };
  }
  try {
    const sp = new URLSearchParams(window.location.search);
    return {
      chatId: sp.get("chat"),
      spaceId: sp.get("space"),
      channelId: sp.get("channel"),
      taskId: sp.get("task"),
    };
  } catch {
    return { chatId: null, spaceId: null, channelId: null, taskId: null };
  }
}

function syncV8Url(location: ActiveLocation, taskId: string | null, authenticated: boolean): void {
  if (typeof window === "undefined") return;
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("ui", "v8");
    if (!authenticated) {
      url.searchParams.delete("chat");
      url.searchParams.delete("space");
      url.searchParams.delete("channel");
      url.searchParams.delete("task");
    } else {
      if (location.mode === "home") {
        url.searchParams.delete("space");
        if (location.chatId) url.searchParams.set("chat", location.chatId);
        else url.searchParams.delete("chat");
        if (location.channelId) url.searchParams.set("channel", location.channelId);
        else url.searchParams.delete("channel");
      } else {
        url.searchParams.delete("chat");
        url.searchParams.set("space", location.spaceId);
        url.searchParams.set("channel", location.channelId);
      }
      if (taskId) url.searchParams.set("task", taskId);
      else url.searchParams.delete("task");
    }
    window.history.replaceState(null, "", url.toString());
  } catch {
    // ignore history errors
  }
}

export interface SpacesV8AppProps {
  readonly onSwitchToClassic: () => void;
}

export default function SpacesV8App({ onSwitchToClassic }: SpacesV8AppProps) {
  const a11yPrefs = useMemo(() => readSystemAccessibilityPreferences(), []);
  const [safeSession, setSafeSession] = useState<SafeStartSession>(() =>
    beginSafeStartSession({
      search: typeof window !== "undefined" ? window.location.search : "",
      accessibility: a11yPrefs,
    }),
  );

  useEffect(() => {
    if (!safeSession.safeMode) {
      const nextState = markSafeStartHealthy({
        themeId: safeSession.themeResult.theme.id,
      });
      setSafeSession((prev) => ({ ...prev, state: nextState }));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Auth & CSRF state
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [authBusy, setAuthBusy] = useState(false);
  const [authTokenInput, setAuthTokenInput] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);
  const [bannerMsg, setBannerMsg] = useState<string | null>(null);
  const csrfRef = useRef<string | null>(null);
  const sessionRef = useRef<SessionInfo | null>(null);
  sessionRef.current = session;

  // Epochs & upload tracking refs
  const authEpochRef = useRef(0);
  const [authEpoch, setAuthEpoch] = useState(0);
  const uploadFilesRef = useRef<Map<string, File>>(new Map());
  const uploadAbortRef = useRef<Map<string, AbortController>>(new Map());
  const initialDeepLinkRef = useRef(readInitialDeepLink());
  const deepLinkAppliedRef = useRef(false);

  // Navigation & Workspace Data
  const [location, setLocation] = useState<ActiveLocation>({ mode: "home", chatId: null, channelId: null });
  const [chats, setChats] = useState<UiChatDto[]>([]);
  const [chatSearch, setChatSearch] = useState("");
  const [includeArchivedChats, setIncludeArchivedChats] = useState(false);
  const [spaces, setSpaces] = useState<UiSpaceDto[]>([]);
  const [channelsBySpace, setChannelsBySpace] = useState<Record<string, UiChannelDto[]>>({});
  const [messages, setMessages] = useState<UiMessageDto[]>([]);
  const [streamingMessages, setStreamingMessages] = useState<UiMessageDto[]>([]);
  const [messagesLoading, setMessagesLoading] = useState(false);
  const [hasMoreOlder, setHasMoreOlder] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [proposalsByChannel, setProposalsByChannel] = useState<Record<string, UiProposalDto[]>>({});

  // Models & Multimodal capability
  const [models, setModels] = useState<ModelCatalogItem[]>([]);
  const [gatewayConnected, setGatewayConnected] = useState(false);
  const [selectedModel, setSelectedModel] = useState("");
  const [multimodalEnabled, setMultimodalEnabled] = useState(false);
  const [multimodalDisabledReason, setMultimodalDisabledReason] = useState<string | null>(
    "認証後に Multimodal 機能を確認します。",
  );

  // Per-target in-memory drafts & attachments (strictly purged on logout/switch)
  const [draftsMap, setDraftsMap] = useState<Record<string, string>>({});
  const [attachmentsByTarget, setAttachmentsByTarget] = useState<Record<string, UploadAttachmentItem[]>>({});
  const [sendingMessage, setSendingMessage] = useState(false);

  // Activity, Approval & Right Panel
  const [activityOpen, setActivityOpen] = useState(false);
  const [activityRefreshSeq, setActivityRefreshSeq] = useState(0);
  const [badgeCounts, setBadgeCounts] = useState<UiActivityBadgeCounts>({
    pendingApprovals: 0,
    runningRuns: 0,
    activeWatches: 0,
  });
  const [approvalTarget, setApprovalTarget] = useState<ApprovalDialogTarget | null>(null);
  const [rightPanelOpen, setRightPanelOpen] = useState(false);
  const [rightPanelTab, setRightPanelTab] = useState<RightPanelTab>("threads");
  const [rightPanelRefreshSeq, setRightPanelRefreshSeq] = useState(0);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [selectedThreadId, setSelectedThreadId] = useState<string | null>(null);
  const [selectedArtifactId, setSelectedArtifactId] = useState<string | null>(null);
  const [pendingThreadOrigin, setPendingThreadOrigin] = useState<UiMessageDto | null>(null);
  const [pendingNoteSource, setPendingNoteSource] = useState<UiMessageDto | null>(null);
  const [emergencyStopped, setEmergencyStopped] = useState(false);

  // Home 200ms hover / 180ms grace flyout
  const [flyOpen, setFlyOpen] = useState(false);
  const [flyPinned, setFlyPinned] = useState(false);
  const homeHoverRef = useRef(false);
  const flyHoverRef = useRef(false);
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const homeBtnRef = useRef<HTMLButtonElement | null>(null);
  const chatSearchRef = useRef(chatSearch);
  chatSearchRef.current = chatSearch;
  const includeArchivedChatsRef = useRef(includeArchivedChats);
  includeArchivedChatsRef.current = includeArchivedChats;
  const chatsFetchSeqRef = useRef(0);
  const activeChannelIdRef = useRef<string | null>(location.channelId);
  activeChannelIdRef.current = location.channelId;
  const messagesFetchSeqRef = useRef(0);
  const olderFetchSeqRef = useRef(0);
  const nextBeforeCursorRef = useRef<string | null>(null);
  const hasMoreOlderRef = useRef(false);
  hasMoreOlderRef.current = hasMoreOlder;
  const loadingOlderRef = useRef(false);
  const hasLoadedOlderRef = useRef(false);
  const channelStreamEpochRef = useRef(0);
  const channelStreamAbortRef = useRef<AbortController | null>(null);
  const seenChannelChunkIdsRef = useRef<Set<string>>(new Set());
  const skipNextChannelAutoRefreshRef = useRef<string | null>(null);

  // Modals / Drawers / Mobile touch swipe
  const [createSpaceOpen, setCreateSpaceOpen] = useState(false);
  const [newSpaceName, setNewSpaceName] = useState("");
  const [newSpaceIcon, setNewSpaceIcon] = useState("");
  const [newSpaceDesc, setNewSpaceDesc] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [studioOpen, setStudioOpen] = useState(false);
  const [studioState, setStudioState] = useState<StudioStateResponse | null>(null);
  const [studioReleases, setStudioReleases] = useState<StudioReleaseDto[]>([]);
  const [studioSafeModeOverride, setStudioSafeModeOverride] = useState(false);
  const [emergencyStudioDisabled, setEmergencyStudioDisabled] = useState(false);
  const [studioRecoveryBanner, setStudioRecoveryBanner] = useState<string | null>(null);
  const quarantinedReportedRef = useRef<Set<string>>(new Set());
  const lastReconciledSigRef = useRef<string | null>(null);
  const [studioThemeReconciled, setStudioThemeReconciled] = useState<ApplyStudioThemeResult | null>(null);
  const [consoleDrawerOpen, setConsoleDrawerOpen] = useState(false);
  const [consoleTarget, setConsoleTarget] = useState<ConsoleToolTarget>("tasks");
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const touchStartRef = useRef<{ x: number; y: number } | null>(null);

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

  // Complete cache/draft/state/SSE/ObjectURL purge on logout or account/tenant/workspace switch (V8-T12)
  const purgeAllClientState = useCallback(() => {
    authEpochRef.current += 1;
    setAuthEpoch((e) => e + 1);
    chatsFetchSeqRef.current += 1;
    messagesFetchSeqRef.current += 1;
    olderFetchSeqRef.current += 1;
    nextBeforeCursorRef.current = null;
    hasMoreOlderRef.current = false;
    loadingOlderRef.current = false;
    hasLoadedOlderRef.current = false;
    channelStreamEpochRef.current += 1;
    channelStreamAbortRef.current?.abort();
    channelStreamAbortRef.current = null;
    deepLinkAppliedRef.current = false;
    for (const ctrl of uploadAbortRef.current.values()) {
      ctrl.abort();
    }
    uploadAbortRef.current.clear();
    uploadFilesRef.current.clear();
    revokeAllObjectUrls();

    setLocation({ mode: "home", chatId: null, channelId: null });
    setChats([]);
    setChatSearch("");
    setIncludeArchivedChats(false);
    setSpaces([]);
    setChannelsBySpace({});
    setMessages([]);
    setStreamingMessages([]);
    seenChannelChunkIdsRef.current.clear();
    skipNextChannelAutoRefreshRef.current = null;
    setMessagesLoading(false);
    setHasMoreOlder(false);
    setLoadingOlder(false);
    setProposalsByChannel({});
    setModels([]);
    setGatewayConnected(false);
    setSelectedModel("");
    setMultimodalEnabled(false);
    setMultimodalDisabledReason("未認証です。");
    setDraftsMap({});
    setAttachmentsByTarget({});
    setSendingMessage(false);
    setActivityOpen(false);
    setBadgeCounts({ pendingApprovals: 0, runningRuns: 0, activeWatches: 0 });
    setApprovalTarget(null);
    setRightPanelOpen(false);
    setActiveTaskId(null);
    setSelectedThreadId(null);
    setSelectedArtifactId(null);
    setPendingThreadOrigin(null);
    setPendingNoteSource(null);
    setEmergencyStopped(false);
    setFlyOpen(false);
    setFlyPinned(false);
    setCreateSpaceOpen(false);
    setNewSpaceName("");
    setNewSpaceIcon("");
    setNewSpaceDesc("");
    setSettingsOpen(false);
    setStudioOpen(false);
    setStudioState(null);
    setStudioReleases([]);
    setStudioSafeModeOverride(false);
    setEmergencyStudioDisabled(false);
    setStudioRecoveryBanner(null);
    quarantinedReportedRef.current.clear();
    lastReconciledSigRef.current = null;
    setStudioThemeReconciled(null);
    clearStudioLkgStorage();
    setConsoleDrawerOpen(false);
    setMobileNavOpen(false);
    setAuthTokenInput("");
    setAuthError(null);
    setBannerMsg(null);
    syncV8Url({ mode: "home", chatId: null, channelId: null }, null, false);
  }, []);

  const clearScopedTransientSelections = useCallback(() => {
    setSelectedThreadId(null);
    setSelectedArtifactId(null);
    setPendingThreadOrigin(null);
    setPendingNoteSource(null);
  }, []);

  const handleUnauthorized = useCallback(() => {
    csrfRef.current = null;
    setSession(null);
    purgeAllClientState();
  }, [purgeAllClientState]);

  const apiFetch = useMemo(
    () => createClientRequest(() => csrfRef.current, handleUnauthorized),
    [handleUnauthorized],
  );
  const apiFetchWithStatus = useMemo(
    () => createClientRequestWithStatus(() => csrfRef.current, handleUnauthorized),
    [handleUnauthorized],
  );

  const applyAuthenticatedSession = useCallback(
    (next: SessionInfo | null, csrf: string | null) => {
      const prev = sessionRef.current;
      const scopeChanged =
        Boolean(prev?.authenticated && next?.authenticated) &&
        (prev?.tenantId !== next?.tenantId ||
          prev?.userId !== next?.userId ||
          prev?.workspaceId !== next?.workspaceId);

      if (!next?.authenticated || scopeChanged) {
        purgeAllClientState();
      }
      csrfRef.current = csrf;
      setSession(next?.authenticated ? next : null);
    },
    [purgeAllClientState],
  );

  const refreshSession = useCallback(async (): Promise<boolean> => {
    setAuthBusy(true);
    setAuthError(null);
    try {
      const info = await apiFetch<SessionInfo>("/v1/auth/session");
      applyAuthenticatedSession(info, info.csrfToken ?? null);
      return Boolean(info.authenticated);
    } catch {
      applyAuthenticatedSession(null, null);
      return false;
    } finally {
      setAuthBusy(false);
    }
  }, [apiFetch, applyAuthenticatedSession]);

  // Restore existing HttpOnly cookie session transparently on mount (ZERO protected /v1/ui/* calls if unauthenticated!)
  useEffect(() => {
    void refreshSession();
  }, [refreshSession]);

  const handleLogin = useCallback(
    async (token: string): Promise<boolean> => {
      setAuthBusy(true);
      setAuthError(null);
      try {
        const info = await apiFetch<SessionInfo>("/v1/auth/session", {
          method: "POST",
          body: JSON.stringify({ token }),
        });
        applyAuthenticatedSession(info, info.csrfToken ?? null);
        setAuthTokenInput("");
        return true;
      } catch (err) {
        setAuthError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
        return false;
      } finally {
        setAuthBusy(false);
      }
    },
    [apiFetch, applyAuthenticatedSession],
  );

  const handleLogout = useCallback(async () => {
    setAuthBusy(true);
    setAuthError(null);
    try {
      await apiFetch("/v1/auth/session", { method: "DELETE" });
      applyAuthenticatedSession(null, null);
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 401) {
        applyAuthenticatedSession(null, null);
      } else {
        setAuthError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      }
    } finally {
      setAuthBusy(false);
    }
  }, [apiFetch, applyAuthenticatedSession]);

  const refreshStudio = useCallback(async () => {
    if (!sessionRef.current?.authenticated) return;
    const myEpoch = authEpochRef.current;
    try {
      const [st, rels] = await Promise.all([
        fetchStudioState(apiFetch),
        listStudioReleases(apiFetch),
      ]);
      if (authEpochRef.current !== myEpoch) return;
      setStudioState(st);
      setStudioReleases(rels);
    } catch (err) {
      if (authEpochRef.current !== myEpoch) return;
      setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    }
  }, [apiFetch]);

  // Theme & Safe-Start actions
  const handleSelectTheme = useCallback(
    (themeId: BuiltInThemeId) => {
      const nextState = persistBuiltInThemeSelection(themeId);
      const themeResult = resolveActiveTheme({
        builtInId: nextState.activeThemeId,
        accessibility: a11yPrefs,
      });
      setStudioSafeModeOverride(false);
      setEmergencyStudioDisabled(false);
      setStudioRecoveryBanner(null);
      setSafeSession((prev) => ({
        ...prev,
        safeMode: false,
        state: nextState,
        themeResult,
        recoveryBanner: null,
      }));
      const activeCustomId = studioState?.activeThemeRelease?.id;
      if (sessionRef.current?.authenticated && activeCustomId) {
        void disableStudioRelease(apiFetch, activeCustomId)
          .then(() => refreshStudio())
          .catch((err) => {
            setBannerMsg(
              `カスタムテーマ無効化に失敗しました: ${
                err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err)
              }`,
            );
          });
      }
    },
    [a11yPrefs, apiFetch, refreshStudio, studioState?.activeThemeRelease?.id],
  );

  const handleEmergencyReset = useCallback(() => {
    const reset = performEmergencyReset({ accessibility: a11yPrefs });
    clearStudioLkgStorage();
    lastReconciledSigRef.current = null;
    setStudioSafeModeOverride(false);
    setEmergencyStudioDisabled(true);
    setStudioRecoveryBanner(null);
    setStudioThemeReconciled(null);
    setSafeSession(reset);
    setEmergencyStopped(false);
  }, [a11yPrefs]);

  const handleToggleSafeMode = useCallback(() => {
    if (emergencyStudioDisabled) {
      setEmergencyStudioDisabled(false);
      setStudioSafeModeOverride(false);
      setSafeSession((prev) => ({
        ...prev,
        safeMode: false,
        recoveryBanner: null,
      }));
      return;
    }
    const currentlySafe = safeSession.safeMode || studioSafeModeOverride;
    if (currentlySafe) {
      setStudioSafeModeOverride(false);
      setSafeSession((prev) => ({
        ...prev,
        safeMode: false,
        recoveryBanner: null,
      }));
    } else {
      setStudioSafeModeOverride(true);
      setSafeSession((prev) => ({
        ...prev,
        safeMode: true,
        recoveryBanner: "Safe-Start モード有効: カスタムテーマとウィジェットを一時停止しています。",
      }));
    }
  }, [emergencyStudioDisabled, safeSession.safeMode, studioSafeModeOverride]);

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
        setCreateSpaceOpen(false);
        setMobileNavOpen(false);
        if (activeInsideFlyout) {
          homeBtnRef.current?.focus();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [handleEmergencyReset]);

  // Load chats, spaces, models, activity badgeCounts & multimodal capabilities ONLY after authentication
  const refreshChats = useCallback(async () => {
    if (!sessionRef.current?.authenticated) return;
    const myEpoch = authEpochRef.current;
    const seq = ++chatsFetchSeqRef.current;
    const items = await listChats(apiFetch, chatSearchRef.current, includeArchivedChatsRef.current);
    if (authEpochRef.current !== myEpoch || chatsFetchSeqRef.current !== seq) return;
    setChats(items);
  }, [apiFetch]);

  const refreshSpaces = useCallback(async () => {
    if (!sessionRef.current?.authenticated) return;
    const myEpoch = authEpochRef.current;
    const items = await listSpaces(apiFetch);
    if (authEpochRef.current !== myEpoch) return;
    setSpaces(items);
  }, [apiFetch]);

  const refreshActivityBadges = useCallback(async () => {
    if (!sessionRef.current?.authenticated) return;
    const myEpoch = authEpochRef.current;
    try {
      const res = await getActivity(apiFetch, "all", 100);
      if (authEpochRef.current !== myEpoch) return;
      setBadgeCounts(res.badgeCounts);
    } catch {
      // Non-fatal badge refresh
    }
  }, [apiFetch]);

  useEffect(() => {
    if (!session?.authenticated) return;
    const myEpoch = authEpochRef.current;
    const initialChatSeq = ++chatsFetchSeqRef.current;
    (async () => {
      try {
        const [chatList, spaceList, actRes, modelRes] = await Promise.all([
          listChats(apiFetch, "", false),
          listSpaces(apiFetch),
          getActivity(apiFetch, "all", 100).catch(() => null),
          fetchAllowedModels(apiFetch).catch(() => null),
        ]);
        if (authEpochRef.current !== myEpoch) return;
        if (chatsFetchSeqRef.current === initialChatSeq) {
          setChats(chatList);
        }
        setSpaces(spaceList);
        if (actRes) setBadgeCounts(actRes.badgeCounts);
        if (modelRes) {
          setModels(modelRes.models ?? []);
          setGatewayConnected(Boolean(modelRes.gatewayConnected));
          const firstSelectable = (modelRes.models ?? []).find((m) => m.selectable);
          if (firstSelectable) {
            setSelectedModel((prev) => prev || firstSelectable.model);
          }
        }

        // Apply initial deep link once if present
        if (!deepLinkAppliedRef.current) {
          deepLinkAppliedRef.current = true;
          const dl = initialDeepLinkRef.current;
          if (dl.spaceId && spaceList.some((sp) => sp.id === dl.spaceId)) {
            const chs = await listChannels(apiFetch, dl.spaceId).catch(() => []);
            if (authEpochRef.current !== myEpoch) return;
            setChannelsBySpace((prev) => ({ ...prev, [dl.spaceId!]: chs }));
            const chId =
              (dl.channelId && chs.some((c) => c.id === dl.channelId) ? dl.channelId : chs[0]?.id) ?? "";
            if (chId) {
              setLocation({ mode: "space", spaceId: dl.spaceId, channelId: chId });
            }
          } else if (dl.chatId) {
            const found = chatList.find((c) => c.id === dl.chatId);
            if (found) {
              setLocation({ mode: "home", chatId: found.id, channelId: found.defaultChannelId });
            }
          }
          if (dl.taskId) {
            setActiveTaskId(dl.taskId);
            setRightPanelTab("runs");
            setRightPanelOpen(true);
          }
        }
      } catch (err) {
        if (authEpochRef.current !== myEpoch) return;
        setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      }

      // Check multimodal capabilities separately so 503 disables upload explicitly
      try {
        const cap = await apiFetch<{ parserIsolation?: string }>("/v1/multimodal/capabilities");
        if (authEpochRef.current !== myEpoch) return;
        if (cap.parserIsolation === "unavailable") {
          setMultimodalEnabled(false);
          setMultimodalDisabledReason("MULTIMODAL_PARSER_UNAVAILABLE");
        } else {
          setMultimodalEnabled(true);
          setMultimodalDisabledReason(null);
        }
      } catch (err) {
        if (authEpochRef.current !== myEpoch) return;
        setMultimodalEnabled(false);
        setMultimodalDisabledReason(
          err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : "MULTIMODAL_UNAVAILABLE",
        );
      }
    })();
  }, [session?.authenticated, session?.userId, session?.tenantId, session?.workspaceId, apiFetch]);

  useEffect(() => {
    if (!session?.authenticated) return;
    void refreshStudio();
  }, [session?.authenticated, session?.userId, session?.tenantId, session?.workspaceId, refreshStudio]);

  const builtInThemeId: BuiltInThemeId = isBuiltInThemeId(safeSession.themeResult.theme.id)
    ? safeSession.themeResult.theme.id
    : DEFAULT_THEME_ID;

  useEffect(() => {
    if (!session?.authenticated || !studioState) {
      lastReconciledSigRef.current = null;
      setStudioThemeReconciled(null);
      return;
    }
    const sig = JSON.stringify([
      authEpoch,
      session.tenantId,
      session.userId,
      session.workspaceId,
      studioState.activeThemeRelease?.id ?? null,
      studioState.activeThemeRelease?.status ?? null,
      studioState.activeThemeRelease?.artifactSha256 ?? null,
      studioState.lkgThemeRelease?.id ?? null,
      studioState.revocationEpoch,
      builtInThemeId,
      a11yPrefs,
      safeSession.safeMode,
      studioSafeModeOverride,
      emergencyStudioDisabled,
    ]);
    if (lastReconciledSigRef.current === sig) return;
    lastReconciledSigRef.current = sig;
    const nextReconciled = reconcileStudioThemeActivation({
      studioState: {
        activeThemeRelease: studioState.activeThemeRelease,
        lkgThemeRelease: studioState.lkgThemeRelease,
        revocationEpoch: studioState.revocationEpoch,
      },
      builtInFallbackId: builtInThemeId,
      accessibility: a11yPrefs,
      forceSafeMode: safeSession.safeMode || studioSafeModeOverride || emergencyStudioDisabled,
    });
    setStudioThemeReconciled(nextReconciled);
  }, [
    authEpoch,
    session?.authenticated,
    session?.tenantId,
    session?.userId,
    session?.workspaceId,
    studioState,
    builtInThemeId,
    a11yPrefs,
    safeSession.safeMode,
    studioSafeModeOverride,
    emergencyStudioDisabled,
  ]);

  const effectiveThemeResult =
    !emergencyStudioDisabled && studioThemeReconciled
      ? studioThemeReconciled.themeResult
      : safeSession.themeResult;
  const effectiveSafeMode = Boolean(
    safeSession.safeMode ||
      studioSafeModeOverride ||
      (!emergencyStudioDisabled && studioThemeReconciled?.safeMode),
  );
  const effectiveRecoveryBanner =
    studioThemeReconciled?.banner ?? studioRecoveryBanner ?? safeSession.recoveryBanner;

  const handleCycleTheme = useCallback(() => {
    const curTheme = effectiveThemeResult.theme;
    let idx = BUILTIN_THEME_LIST.findIndex((t) => t.id === curTheme.id);
    if (idx < 0) {
      idx = BUILTIN_THEME_LIST.findIndex((t) => t.base === curTheme.base);
    }
    const next = BUILTIN_THEME_LIST[(Math.max(0, idx) + 1) % BUILTIN_THEME_LIST.length];
    if (next && BUILTIN_THEME_LIST.some((t) => t.id === next.id)) {
      handleSelectTheme(next.id as BuiltInThemeId);
    }
  }, [effectiveThemeResult.theme, handleSelectTheme]);

  useEffect(() => {
    if (studioThemeReconciled?.banner) {
      setStudioRecoveryBanner(studioThemeReconciled.banner);
    }
  }, [studioThemeReconciled?.banner]);

  useEffect(() => {
    if (!session?.authenticated || !studioThemeReconciled?.quarantinedReleaseId) return;
    const qId = studioThemeReconciled.quarantinedReleaseId;
    if (quarantinedReportedRef.current.has(qId)) return;
    quarantinedReportedRef.current.add(qId);
    void quarantineStudioRelease(apiFetch, qId, {
      faultCode: "CLIENT_RENDER_FAULT",
      reason: studioThemeReconciled.faultReason ?? "Crash loop or invalid studio theme quarantined",
    })
      .then(() => refreshStudio())
      .catch((err) => {
        setBannerMsg(
          `テーマ隔離の報告に失敗しました: ${
            err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err)
          }`,
        );
      });
  }, [
    session?.authenticated,
    studioThemeReconciled?.quarantinedReleaseId,
    studioThemeReconciled?.faultReason,
    apiFetch,
    refreshStudio,
  ]);

  useEffect(() => {
    if (
      !session?.authenticated ||
      effectiveSafeMode ||
      emergencyStudioDisabled ||
      !studioThemeReconciled?.activeReleaseId ||
      studioThemeReconciled.quarantinedReleaseId
    ) {
      return;
    }
    const activeRelId = studioThemeReconciled.activeReleaseId;
    markStudioRenderCompleted(activeRelId);
  }, [
    session?.authenticated,
    effectiveSafeMode,
    emergencyStudioDisabled,
    studioThemeReconciled,
  ]);

  const handleQuarantineWidget = useCallback(
    (releaseId: string, reason: string) => {
      if (!sessionRef.current?.authenticated) return;
      void quarantineStudioRelease(apiFetch, releaseId, {
        faultCode: "WIDGET_RENDER_FAULT",
        reason,
      })
        .then(() => refreshStudio())
        .catch((err) => {
          setBannerMsg(
            `ウィジェット隔離の報告に失敗しました: ${
              err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err)
            }`,
          );
        });
    },
    [apiFetch, refreshStudio],
  );

  useEffect(() => {
    if (!session?.authenticated) return;
    void refreshChats().catch(() => undefined);
  }, [chatSearch, includeArchivedChats, session?.authenticated, refreshChats]);

  // Sync URL with current location
  useEffect(() => {
    syncV8Url(location, activeTaskId, Boolean(session?.authenticated));
  }, [location, activeTaskId, session?.authenticated]);

  // Load channels when switching to a Space
  useEffect(() => {
    if (!session?.authenticated || location.mode !== "space") return;
    const myEpoch = authEpochRef.current;
    const spId = location.spaceId;
    (async () => {
      try {
        const chs = await listChannels(apiFetch, spId);
        if (authEpochRef.current !== myEpoch) return;
        setChannelsBySpace((prev) => ({ ...prev, [spId]: chs }));
      } catch (err) {
        if (authEpochRef.current !== myEpoch) return;
        setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      }
    })();
  }, [session?.authenticated, location, apiFetch]);

  useEffect(() => () => {
    channelStreamAbortRef.current?.abort();
  }, []);

  const startChannelStream = useCallback(
    async (
      targetChannelId: string,
      taskId: string | null,
      seedRuns?: readonly UiActiveRunStreamDto[],
    ) => {
      if (!sessionRef.current?.authenticated) return;
      const myEpoch = authEpochRef.current;
      const myStreamEpoch = ++channelStreamEpochRef.current;
      channelStreamAbortRef.current?.abort();
      const ctrl = new AbortController();
      channelStreamAbortRef.current = ctrl;
      seenChannelChunkIdsRef.current.clear();

      const pendingRunIds = new Set<string>();
      const finalizedRunIds = new Set<string>();
      if (seedRuns && seedRuns.length > 0) {
        const nowIso = new Date().toISOString();
        for (const r of seedRuns) {
          pendingRunIds.add(r.runId);
          for (const cid of r.chunkIds ?? []) {
            seenChannelChunkIdsRef.current.add(cid);
          }
        }
        setStreamingMessages(
          seedRuns.map((r) => ({
            id: `stream-${r.runId}`,
            spaceId: "",
            channelId: targetChannelId,
            threadId: null,
            role: "assistant",
            content: r.provisionalContent,
            taskId: r.taskId,
            runId: r.runId,
            artifactIds: [],
            uiSurface: null,
            proposalId: null,
            idempotencyKey: null,
            replyToMessageId: r.replyToMessageId,
            deliveryStatus: "streaming",
            createdAt: nowIso,
          })),
        );
      }

      const isStale = () =>
        ctrl.signal.aborted ||
        authEpochRef.current !== myEpoch ||
        channelStreamEpochRef.current !== myStreamEpoch ||
        activeChannelIdRef.current !== targetChannelId;

      const isComplete = () => finalizedRunIds.size > 0 && pendingRunIds.size === 0;

      let afterSeq = 0;
      let afterCursor: string | null =
        seedRuns && seedRuns.length === 1 ? (seedRuns[0].nextCursor ?? null) : null;
      for (let attempt = 0; attempt < 20 && !isStale() && !isComplete(); attempt += 1) {
        try {
          const res = await streamChannelMessages(targetChannelId, {
            taskId,
            afterSeq,
            afterCursor,
            follow: true,
            maxPolls: 40,
            signal: ctrl.signal,
            onDelta: (ev) => {
              if (isStale() || !ev.runId) return;
              if (ev.chunkId) {
                if (seenChannelChunkIdsRef.current.has(ev.chunkId)) return;
                seenChannelChunkIdsRef.current.add(ev.chunkId);
              }
              if (!taskId && !finalizedRunIds.has(ev.runId)) {
                pendingRunIds.add(ev.runId);
              }
              setStreamingMessages((prev) => {
                const idx = prev.findIndex((m) => m.runId === ev.runId);
                if (idx >= 0) {
                  const next = prev.slice();
                  next[idx] = { ...next[idx], content: next[idx].content + ev.delta, deliveryStatus: "streaming" };
                  return next;
                }
                return [
                  ...prev,
                  {
                    id: `stream-${ev.runId}`,
                    spaceId: "",
                    channelId: targetChannelId,
                    threadId: null,
                    role: "assistant",
                    content: ev.delta,
                    taskId: ev.taskId,
                    runId: ev.runId,
                    artifactIds: [],
                    uiSurface: null,
                    proposalId: null,
                    idempotencyKey: null,
                    replyToMessageId: ev.replyToMessageId,
                    deliveryStatus: "streaming",
                    createdAt: new Date().toISOString(),
                  },
                ];
              });
            },
            onState: (ev) => {
              if (isStale() || !ev.runId) return;
              if (!taskId && !finalizedRunIds.has(ev.runId)) {
                pendingRunIds.add(ev.runId);
              }
            },
            onFinal: (finalMsg) => {
              if (isStale()) return;
              if (finalMsg.runId) {
                finalizedRunIds.add(finalMsg.runId);
                pendingRunIds.delete(finalMsg.runId);
              } else if (taskId) {
                pendingRunIds.clear();
              }
              setStreamingMessages((prev) => prev.filter((m) => m.runId !== finalMsg.runId));
              setMessages((prev) => mergeMessagesById(prev, [finalMsg]));
              void refreshActivityBadges();
              setRightPanelRefreshSeq((s) => s + 1);
            },
          });
          afterSeq = Math.max(afterSeq, res.lastSeq);
          for (const rid of res.finalRunIds) {
            finalizedRunIds.add(rid);
            pendingRunIds.delete(rid);
          }
          if (pendingRunIds.size <= 1 && res.lastCursor) {
            afterCursor = res.lastCursor;
          } else if (pendingRunIds.size > 1) {
            afterCursor = null;
          }
          if (res.unauthorized) break;
          if (!isComplete() && !isStale()) {
            const refreshed = await fetchChannelMessages(apiFetch, targetChannelId, { limit: 50 });
            if (isStale()) break;
            setMessages((prev) => mergeMessagesById(prev, refreshed.items));
            if (!hasLoadedOlderRef.current) {
              setHasMoreOlder(refreshed.pageInfo.hasMoreOlder);
              nextBeforeCursorRef.current = refreshed.pageInfo.nextBeforeCursor;
            }
            if (refreshed.activeRuns.length === 0) {
              pendingRunIds.clear();
              setStreamingMessages([]);
              void refreshActivityBadges();
              setRightPanelRefreshSeq((s) => s + 1);
              break;
            }
            for (const r of refreshed.activeRuns) {
              if (!finalizedRunIds.has(r.runId)) {
                pendingRunIds.add(r.runId);
              }
            }
          }
        } catch (err) {
          if (isStale() || (err instanceof DOMException && err.name === "AbortError")) break;
          await new Promise((r) => setTimeout(r, 300));
        }
      }
    },
    [apiFetch, refreshActivityBadges],
  );

  // Load channel messages when active channel changes
  const refreshMessages = useCallback(async () => {
    if (!sessionRef.current?.authenticated || !location.channelId) {
      messagesFetchSeqRef.current += 1;
      olderFetchSeqRef.current += 1;
      nextBeforeCursorRef.current = null;
      hasMoreOlderRef.current = false;
      loadingOlderRef.current = false;
      hasLoadedOlderRef.current = false;
      channelStreamEpochRef.current += 1;
      channelStreamAbortRef.current?.abort();
      seenChannelChunkIdsRef.current.clear();
      setMessages([]);
      setStreamingMessages([]);
      setMessagesLoading(false);
      setHasMoreOlder(false);
      setLoadingOlder(false);
      return;
    }
    const myEpoch = authEpochRef.current;
    const targetChannelId = location.channelId;
    const seq = ++messagesFetchSeqRef.current;
    olderFetchSeqRef.current += 1;
    nextBeforeCursorRef.current = null;
    hasMoreOlderRef.current = false;
    loadingOlderRef.current = false;
    hasLoadedOlderRef.current = false;
    channelStreamEpochRef.current += 1;
    channelStreamAbortRef.current?.abort();
    seenChannelChunkIdsRef.current.clear();
    setStreamingMessages([]);
    setHasMoreOlder(false);
    setLoadingOlder(false);
    setMessagesLoading(true);
    try {
      const res = await fetchChannelMessages(apiFetch, targetChannelId, { limit: 50 });
      if (
        authEpochRef.current !== myEpoch ||
        messagesFetchSeqRef.current !== seq ||
        activeChannelIdRef.current !== targetChannelId
      ) {
        return;
      }
      setMessages(res.items);
      setHasMoreOlder(res.pageInfo.hasMoreOlder);
      nextBeforeCursorRef.current = res.pageInfo.nextBeforeCursor;
      if (res.activeRuns.length > 0) {
        void startChannelStream(
          targetChannelId,
          res.activeRuns.length === 1 ? res.activeRuns[0].taskId : null,
          res.activeRuns,
        );
      }
    } catch (err) {
      if (
        authEpochRef.current !== myEpoch ||
        messagesFetchSeqRef.current !== seq ||
        activeChannelIdRef.current !== targetChannelId
      ) {
        return;
      }
      setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      if (
        authEpochRef.current === myEpoch &&
        messagesFetchSeqRef.current === seq &&
        activeChannelIdRef.current === targetChannelId
      ) {
        setMessagesLoading(false);
      }
    }
  }, [apiFetch, location.channelId, startChannelStream]);

  const loadOlderMessages = useCallback(async () => {
    if (!sessionRef.current?.authenticated || !location.channelId) return;
    if (loadingOlderRef.current || !hasMoreOlderRef.current) return;
    const beforeCursor = nextBeforeCursorRef.current;
    if (!beforeCursor) return;

    const myEpoch = authEpochRef.current;
    const targetChannelId = location.channelId;
    const myScopeSeq = messagesFetchSeqRef.current;
    const myOlderSeq = ++olderFetchSeqRef.current;

    loadingOlderRef.current = true;
    setLoadingOlder(true);
    try {
      const res = await fetchChannelMessages(apiFetch, targetChannelId, {
        limit: 50,
        before: beforeCursor,
      });
      if (
        authEpochRef.current !== myEpoch ||
        messagesFetchSeqRef.current !== myScopeSeq ||
        olderFetchSeqRef.current !== myOlderSeq ||
        activeChannelIdRef.current !== targetChannelId
      ) {
        return;
      }
      hasLoadedOlderRef.current = true;
      if (res.items.length > 0) {
        setMessages((prev) => mergeMessagesById(prev, res.items));
      }
      setHasMoreOlder(res.pageInfo.hasMoreOlder);
      nextBeforeCursorRef.current = res.pageInfo.nextBeforeCursor;
    } catch (err) {
      if (
        authEpochRef.current === myEpoch &&
        messagesFetchSeqRef.current === myScopeSeq &&
        olderFetchSeqRef.current === myOlderSeq &&
        activeChannelIdRef.current === targetChannelId
      ) {
        setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      }
    } finally {
      if (
        authEpochRef.current === myEpoch &&
        messagesFetchSeqRef.current === myScopeSeq &&
        olderFetchSeqRef.current === myOlderSeq &&
        activeChannelIdRef.current === targetChannelId
      ) {
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }, [apiFetch, location.channelId]);

  useEffect(() => {
    if (!session?.authenticated || !location.channelId) {
      skipNextChannelAutoRefreshRef.current = null;
      messagesFetchSeqRef.current += 1;
      olderFetchSeqRef.current += 1;
      nextBeforeCursorRef.current = null;
      hasMoreOlderRef.current = false;
      loadingOlderRef.current = false;
      hasLoadedOlderRef.current = false;
      channelStreamEpochRef.current += 1;
      channelStreamAbortRef.current?.abort();
      seenChannelChunkIdsRef.current.clear();
      setMessages([]);
      setStreamingMessages([]);
      setMessagesLoading(false);
      setHasMoreOlder(false);
      setLoadingOlder(false);
      return;
    }
    if (skipNextChannelAutoRefreshRef.current === location.channelId) {
      skipNextChannelAutoRefreshRef.current = null;
      return;
    }
    skipNextChannelAutoRefreshRef.current = null;
    void refreshMessages();
  }, [session?.authenticated, location.channelId, refreshMessages]);

  // Hover flyout timers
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

  const draftKey =
    location.mode === "home"
      ? location.chatId
        ? `chat:${location.chatId}`
        : "home:new"
      : `channel:${location.channelId}`;
  const currentDraftText = draftsMap[draftKey] ?? "";
  const currentAttachments = attachmentsByTarget[draftKey] ?? [];

  const updateTargetAttachment = useCallback(
    (targetKey: string, localId: string, updater: (prev: UploadAttachmentItem) => UploadAttachmentItem) => {
      setAttachmentsByTarget((prev) => ({
        ...prev,
        [targetKey]: (prev[targetKey] ?? []).map((item) => (item.localId === localId ? updater(item) : item)),
      }));
    },
    [],
  );

  const runChunkedUpload = useCallback(
    async (targetKey: string, localId: string, file: File) => {
      const myEpoch = authEpochRef.current;
      const ctrl = new AbortController();
      uploadAbortRef.current.set(localId, ctrl);

      if (file.size <= 0 || file.size > MAX_UPLOAD_BYTES) {
        updateTargetAttachment(targetKey, localId, (x) => ({
          ...x,
          status: "failed",
          errorMessage: "FILE_SIZE_REQUIRES_1_BYTE_TO_20_MIB",
        }));
        uploadAbortRef.current.delete(localId);
        return;
      }

      updateTargetAttachment(targetKey, localId, (x) => ({
        ...x,
        status: "uploading",
        progressPct: 2,
        errorMessage: null,
      }));

      try {
        const bytes = await file.arrayBuffer();
        if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;
        const digest = hexDigest(await crypto.subtle.digest("SHA-256", bytes));
        if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;

        const started = await apiFetch<{ uploadId: string }>("/v1/multimodal/uploads", {
          method: "POST",
          signal: ctrl.signal,
          body: JSON.stringify({
            fileName: file.name,
            declaredMediaType: file.type || "application/octet-stream",
            byteLength: file.size,
            sha256: digest,
            idempotencyKey: `v8-${localId}-${digest.slice(0, 24)}`,
          }),
        });
        if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;

        for (let offset = 0, idx = 0; offset < file.size; offset += UPLOAD_CHUNK_BYTES, idx += 1) {
          if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;
          const end = Math.min(offset + UPLOAD_CHUNK_BYTES, file.size);
          const part = bytes.slice(offset, end);
          const chunkSha = hexDigest(await crypto.subtle.digest("SHA-256", part));
          await apiFetch(`/v1/multimodal/uploads/${encodeURIComponent(started.uploadId)}/chunks/${idx}`, {
            method: "PUT",
            signal: ctrl.signal,
            headers: {
              "Content-Type": "application/octet-stream",
              "X-Chunk-Sha256": chunkSha,
            },
            body: part,
          });
          const pct = Math.min(90, Math.max(5, Math.round((end / file.size) * 90)));
          updateTargetAttachment(targetKey, localId, (x) => ({ ...x, progressPct: pct }));
        }

        if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;
        updateTargetAttachment(targetKey, localId, (x) => ({ ...x, status: "verifying", progressPct: 95 }));

        const completed = await apiFetch<{ artifactId: string }>(
          `/v1/multimodal/uploads/${encodeURIComponent(started.uploadId)}/complete`,
          { method: "POST", signal: ctrl.signal, body: "{}" },
        );
        if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;

        // Best-effort parse job so Runtime ingest_file_readonly can inspect attached files immediately.
        try {
          const job = await apiFetch<{ jobId?: string }>(
            `/v1/multimodal/artifacts/${encodeURIComponent(completed.artifactId)}/jobs`,
            {
              method: "POST",
              signal: ctrl.signal,
              body: JSON.stringify({
                requestedFields: ["summary", "text"],
                allowLocalOcr: false,
                idempotencyKey: `v8-parse-${completed.artifactId}`,
              }),
            },
          );
          if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;
          if (job?.jobId) {
            await apiFetch(`/v1/multimodal/jobs/${encodeURIComponent(job.jobId)}/run`, {
              method: "POST",
              signal: ctrl.signal,
              body: "{}",
            });
          }
        } catch (parseErr) {
          if (ctrl.signal.aborted || (parseErr instanceof DOMException && parseErr.name === "AbortError")) {
            throw parseErr;
          }
          // Gracefully continue when multimodal parser is disabled (503) or unsupported format
        }
        if (authEpochRef.current !== myEpoch || ctrl.signal.aborted) return;

        updateTargetAttachment(targetKey, localId, (x) => ({
          ...x,
          status: "uploaded",
          progressPct: 100,
          artifactId: completed.artifactId,
          errorMessage: null,
        }));
      } catch (err) {
        if (ctrl.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) {
          updateTargetAttachment(targetKey, localId, (x) => ({
            ...x,
            status: "cancelled",
            errorMessage: "CANCELLED",
          }));
        } else {
          if (err instanceof ApiClientError && err.status === 503) {
            setMultimodalEnabled(false);
            setMultimodalDisabledReason(`${err.code} (HTTP 503)`);
          }
          const msg = err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err);
          updateTargetAttachment(targetKey, localId, (x) => ({
            ...x,
            status: "failed",
            errorMessage: msg,
          }));
        }
      } finally {
        uploadAbortRef.current.delete(localId);
      }
    },
    [apiFetch, updateTargetAttachment],
  );

  const handleAddFiles = useCallback(
    (files: FileList | File[]) => {
      const list = Array.from(files);
      if (list.length === 0) return;
      const targetKey = draftKey;
      const newItems: UploadAttachmentItem[] = list.map((f) => {
        const localId = makeIdempotencyKey("upl");
        uploadFilesRef.current.set(localId, f);
        return {
          localId,
          fileName: f.name,
          sizeBytes: f.size,
          mimeType: f.type || "application/octet-stream",
          status: "queued",
          progressPct: 0,
          artifactId: null,
          errorMessage: null,
        };
      });
      setAttachmentsByTarget((prev) => ({
        ...prev,
        [targetKey]: [...(prev[targetKey] ?? []), ...newItems],
      }));
      for (const item of newItems) {
        const f = uploadFilesRef.current.get(item.localId);
        if (f) {
          void runChunkedUpload(targetKey, item.localId, f);
        }
      }
    },
    [draftKey, runChunkedUpload],
  );

  const handleRetryAttachment = useCallback(
    (localId: string) => {
      const file = uploadFilesRef.current.get(localId);
      if (!file) return;
      void runChunkedUpload(draftKey, localId, file);
    },
    [draftKey, runChunkedUpload],
  );

  const handleCancelAttachment = useCallback(
    (localId: string) => {
      uploadAbortRef.current.get(localId)?.abort();
      updateTargetAttachment(draftKey, localId, (x) => ({
        ...x,
        status: "cancelled",
        errorMessage: "CANCELLED",
      }));
    },
    [draftKey, updateTargetAttachment],
  );

  const handleRemoveAttachment = useCallback(
    (localId: string) => {
      uploadAbortRef.current.get(localId)?.abort();
      uploadAbortRef.current.delete(localId);
      uploadFilesRef.current.delete(localId);
      setAttachmentsByTarget((prev) => ({
        ...prev,
        [draftKey]: (prev[draftKey] ?? []).filter((x) => x.localId !== localId),
      }));
    },
    [draftKey],
  );

  const handleSubmitComposer = useCallback(async () => {
    const content = currentDraftText.trim();
    const uploadedArtifactIds = currentAttachments
      .filter((a) => a.status === "uploaded" && a.artifactId)
      .map((a) => a.artifactId!);
    if ((!content && uploadedArtifactIds.length === 0) || sendingMessage) return;

    setSendingMessage(true);
    setBannerMsg(null);
    const sourceKey = draftKey;
    const myEpoch = authEpochRef.current;

    try {
      let targetChannelId = location.channelId;
      let createdChat: UiChatDto | null = null;
      if (location.mode === "home" && (!location.chatId || !targetChannelId)) {
        const created = await createChat(apiFetch, {
          title: (content || "新しいチャット").slice(0, 40),
        });
        if (authEpochRef.current !== myEpoch) return;
        createdChat = created;
        targetChannelId = created.defaultChannelId;
        setChats((prev) => [created, ...prev]);
      }
      if (!targetChannelId) {
        setBannerMsg("送信先チャンネルを特定できません。");
        return;
      }

      let postedMessage: UiMessageDto;
      let taskDispatchError: { code: string; message: string } | null = null;
      if (content.startsWith("/ui-reply ")) {
        const replyPrompt = content.slice("/ui-reply ".length).trim() || "サマリーカード";
        const gen = await generateStudioArtifact(apiFetch, {
          packageKind: "ephemeral-reply",
          prompt: replyPrompt,
          targetScope: targetChannelId,
        });
        if (authEpochRef.current !== myEpoch) return;
        if (gen.status !== "PREVIEW_READY" || !gen.artifact) {
          setBannerMsg(`Studio reply の生成に失敗しました: ${gen.errorLog[0] ?? gen.status}`);
          return;
        }
        const studioRes = await postStudioReply(apiFetch, targetChannelId, {
          content: replyPrompt,
          uiSurface: gen.artifact,
          draftId: gen.draft?.id ?? undefined,
          releaseId: gen.release?.id ?? undefined,
        });
        postedMessage = studioRes.message;
      } else {
        const res = await postChannelMessage(apiFetch, targetChannelId, {
          content: content || "添付ファイルを解析してください。",
          model: selectedModel || null,
          artifactIds: uploadedArtifactIds,
          dispatchTask: true,
        });
        postedMessage = res.message;
        taskDispatchError = res.taskDispatchError;
      }
      if (authEpochRef.current !== myEpoch) return;

      setDraftsMap((prev) => ({ ...prev, [sourceKey]: "" }));
      setAttachmentsByTarget((prev) => ({ ...prev, [sourceKey]: [] }));
      if (taskDispatchError) {
        setBannerMsg(`タスク投入警告 (${taskDispatchError.code}): ${taskDispatchError.message}`);
      }
      if (postedMessage.taskId) {
        setActiveTaskId(postedMessage.taskId);
      }

      const msgFetchSeq = ++messagesFetchSeqRef.current;
      const fetched = await fetchChannelMessages(apiFetch, targetChannelId, { limit: 50 });
      if (authEpochRef.current !== myEpoch) return;
      if (createdChat) {
        skipNextChannelAutoRefreshRef.current = targetChannelId;
        activeChannelIdRef.current = targetChannelId;
        olderFetchSeqRef.current += 1;
        hasLoadedOlderRef.current = false;
        loadingOlderRef.current = false;
        setLoadingOlder(false);
        setLocation({ mode: "home", chatId: createdChat.id, channelId: targetChannelId });
      }
      if (
        messagesFetchSeqRef.current === msgFetchSeq &&
        activeChannelIdRef.current === targetChannelId
      ) {
        if (createdChat) {
          setMessages(fetched.items);
          setHasMoreOlder(fetched.pageInfo.hasMoreOlder);
          nextBeforeCursorRef.current = fetched.pageInfo.nextBeforeCursor;
        } else {
          setMessages((prev) => mergeMessagesById(prev, fetched.items));
          if (!hasLoadedOlderRef.current) {
            setHasMoreOlder(fetched.pageInfo.hasMoreOlder);
            nextBeforeCursorRef.current = fetched.pageInfo.nextBeforeCursor;
          }
        }
        const alreadyFinalized = Boolean(
          postedMessage.runId &&
            fetched.items.some((m) => m.role === "assistant" && m.runId === postedMessage.runId),
        );
        if (fetched.activeRuns.length > 0) {
          void startChannelStream(
            targetChannelId,
            fetched.activeRuns.length === 1 ? fetched.activeRuns[0].taskId : null,
            fetched.activeRuns,
          );
        } else if (postedMessage.taskId && postedMessage.runId && !alreadyFinalized) {
          void startChannelStream(targetChannelId, postedMessage.taskId, [
            {
              runId: postedMessage.runId,
              taskId: postedMessage.taskId,
              replyToMessageId: postedMessage.id,
              status: "RUNNING",
              provisionalContent: "",
            },
          ]);
        }
      }
      void refreshActivityBadges();
      setRightPanelRefreshSeq((s) => s + 1);
    } catch (err) {
      setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setSendingMessage(false);
    }
  }, [
    apiFetch,
    currentAttachments,
    currentDraftText,
    draftKey,
    location,
    refreshActivityBadges,
    selectedModel,
    sendingMessage,
    startChannelStream,
  ]);

  const handleOpenSpaceById = useCallback(
    async (spaceId: string) => {
      setActivityOpen(false);
      setFlyOpen(false);
      setFlyPinned(false);
      setMobileNavOpen(false);
      const cached = channelsBySpace[spaceId];
      const sp = spaces.find((s) => s.id === spaceId);
      let channelId = sp?.defaultChannelId ?? cached?.find((c) => c.isDefault || c.kind === "main")?.id ?? cached?.[0]?.id;
      if (!channelId) {
        try {
          const chs = await listChannels(apiFetch, spaceId);
          setChannelsBySpace((prev) => ({ ...prev, [spaceId]: chs }));
          channelId = chs.find((c) => c.isDefault || c.kind === "main")?.id ?? chs[0]?.id;
        } catch (err) {
          setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
          return;
        }
      }
      if (channelId) {
        clearScopedTransientSelections();
        setLocation({ mode: "space", spaceId, channelId });
      }
    },
    [apiFetch, channelsBySpace, clearScopedTransientSelections, spaces],
  );

  const handleCreateSpaceSubmit = async () => {
    if (!newSpaceName.trim()) return;
    setBannerMsg(null);
    try {
      const res = await createSpace(apiFetch, {
        name: newSpaceName.trim(),
        icon: newSpaceIcon.trim() || null,
        description: newSpaceDesc.trim(),
      });
      setSpaces((prev) => [res.space, ...prev]);
      setChannelsBySpace((prev) => ({ ...prev, [res.space.id]: [res.defaultChannel] }));
      setNewSpaceName("");
      setNewSpaceIcon("");
      setNewSpaceDesc("");
      setCreateSpaceOpen(false);
      setActivityOpen(false);
      clearScopedTransientSelections();
      setLocation({ mode: "space", spaceId: res.space.id, channelId: res.defaultChannel.id });
    } catch (err) {
      setBannerMsg(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    }
  };

  const handleJumpFromActivity = useCallback(
    async (item: UiActivityItem) => {
      setActivityOpen(false);
      clearScopedTransientSelections();
      if (item.chatId) {
        const foundChat = chats.find((c) => c.id === item.chatId);
        const chId = item.channelId ?? foundChat?.defaultChannelId ?? null;
        setLocation({ mode: "home", chatId: item.chatId, channelId: chId });
      } else if (item.spaceId && item.channelId) {
        setLocation({ mode: "space", spaceId: item.spaceId, channelId: item.channelId });
      }
      if (item.threadId) {
        setSelectedThreadId(item.threadId);
        setRightPanelTab("threads");
        setRightPanelOpen(true);
      } else if (item.taskId) {
        setActiveTaskId(item.taskId);
        setRightPanelTab("runs");
        setRightPanelOpen(true);
      }
    },
    [chats, clearScopedTransientSelections],
  );

  const handleTrustedEmergencyStop = async () => {
    if (activeTaskId && session?.authenticated) {
      try {
        await controlTask(apiFetch, activeTaskId, "cancel");
        setEmergencyStopped(true);
        setBannerMsg(`Task ${activeTaskId.slice(0, 8)} へ停止 (cancel) を送信しました。`);
        setRightPanelRefreshSeq((s) => s + 1);
        setActivityRefreshSeq((s) => s + 1);
      } catch (err) {
        setBannerMsg(
          `緊急停止に失敗しました（停止扱いにしていません）: ${
            err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err)
          }`,
        );
      }
      return;
    }
    setEmergencyStopped((prev) => !prev);
  };

  const handleOpenPendingApprovalFromBar = async () => {
    if (!session?.authenticated) return;
    if (activeTaskId) {
      try {
        const task = await fetchFullTask(apiFetch, activeTaskId);
        const pending = task.approvals.find((a) => a.decision === "PENDING") ?? task.approvals[0];
        if (pending) {
          setApprovalTarget({ taskId: task.id, approval: pending, originTitle: task.goalText ?? undefined });
          return;
        }
      } catch {
        // Fallback to ActivityCenter
      }
    }
    setActivityOpen(true);
  };

  const handleTaskUpdated = useCallback(() => {
    setActivityRefreshSeq((s) => s + 1);
    void refreshActivityBadges();
  }, [refreshActivityBadges]);

  const activeSpace = location.mode === "space" ? spaces.find((s) => s.id === location.spaceId) ?? null : null;
  const activeSpaceChannels = location.mode === "space" ? (channelsBySpace[location.spaceId] ?? []) : [];
  const activeChannel =
    location.mode === "space"
      ? activeSpaceChannels.find((c) => c.id === location.channelId) ?? activeSpaceChannels[0] ?? null
      : null;
  const activeChat = location.mode === "home" && location.chatId ? chats.find((c) => c.id === location.chatId) ?? null : null;
  const activeProposals = location.channelId ? (proposalsByChannel[location.channelId] ?? []) : [];
  const mergedMessages = useMemo(() => {
    const finalizedRuns = new Set(
      messages.filter((m) => m.role === "assistant" && m.runId).map((m) => m.runId!),
    );
    const pending = streamingMessages.filter((m) => !m.runId || !finalizedRuns.has(m.runId));
    return pending.length > 0 ? [...messages, ...pending] : messages;
  }, [messages, streamingMessages]);

  const feedMode: "home_empty" | "chat" | "space_channel" =
    location.mode === "space" ? "space_channel" : location.chatId ? "chat" : "home_empty";
  const feedTitle =
    location.mode === "space"
      ? `${activeSpace?.name ?? "スペース"} / #${activeChannel?.name ?? "メイン"}`
      : activeChat?.title ?? "新しいチャット";

  const themeVars = useMemo(
    () => themeToCssVars(effectiveThemeResult.theme, effectiveThemeResult.componentTokens),
    [effectiveThemeResult],
  );

  const flyVisible = flyOpen || flyPinned;
  const appClasses = [
    "v8-app",
    "v8-mobile-safe-root",
    location.mode === "home" ? "is-home" : "is-space",
    rightPanelOpen ? "panel-open" : "panel-closed",
    mobileNavOpen ? "nav-open" : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div
      id="v8-app"
      className={appClasses}
      style={themeVars as React.CSSProperties}
      data-testid="v8-shell-root"
      data-theme-id={effectiveThemeResult.theme.id}
      data-theme-base={effectiveThemeResult.theme.base}
      data-safe-mode={effectiveSafeMode ? "true" : "false"}
      data-studio-theme-release-id={studioThemeReconciled?.activeReleaseId ?? ""}
      onTouchStart={(e) => {
        const t = e.touches[0];
        if (t) touchStartRef.current = { x: t.clientX, y: t.clientY };
      }}
      onTouchEnd={(e) => {
        const start = touchStartRef.current;
        const t = e.changedTouches[0];
        touchStartRef.current = null;
        if (!start || !t) return;
        const dx = t.clientX - start.x;
        const dy = t.clientY - start.y;
        if (Math.abs(dy) > 60) return;
        if (start.x <= 28 && dx >= 48) {
          setMobileNavOpen(true);
        } else if (mobileNavOpen && dx <= -48) {
          setMobileNavOpen(false);
        }
      }}
    >
      {mobileNavOpen && (
        <div
          className="v8-mobile-backdrop"
          data-testid="v8-mobile-backdrop"
          aria-hidden="true"
          onClick={() => setMobileNavOpen(false)}
        />
      )}

      {/* Left Vertical Rail */}
      <nav id="v8-rail" className="v8-rail" aria-label="スペースナビゲーション" data-testid="v8-rail">
        <button
          ref={homeBtnRef}
          type="button"
          className={`v8-space-btn v8-space-home ${location.mode === "home" && !activityOpen ? "active" : ""}`}
          data-testid="v8-rail-home"
          data-space="home"
          aria-label="ホーム"
          aria-current={location.mode === "home" && !activityOpen ? "page" : undefined}
          onMouseEnter={() => {
            homeHoverRef.current = true;
            scheduleFlyOpen();
          }}
          onMouseLeave={() => {
            homeHoverRef.current = false;
            scheduleFlyClose();
          }}
          onClick={() => {
            clearFlyTimers();
            setActivityOpen(false);
            if (location.mode !== "home") {
              clearScopedTransientSelections();
              setLocation({ mode: "home", chatId: null, channelId: null });
              setFlyOpen(false);
              setFlyPinned(false);
            } else {
              if (!flyPinned) {
                setFlyOpen(true);
                setFlyPinned(true);
              } else {
                setFlyOpen(false);
                setFlyPinned(false);
              }
            }
          }}
        >
          H
        </button>

        <button
          type="button"
          className={`v8-space-btn ${activityOpen ? "active" : ""}`}
          data-testid="v8-rail-activity"
          aria-label={`アクティビティ (承認待ち ${badgeCounts.pendingApprovals}件)`}
          aria-pressed={activityOpen}
          onClick={() => setActivityOpen((o) => !o)}
        >
          ACT
          {badgeCounts.pendingApprovals > 0 && (
            <span className="v8-rail-badge" data-testid="v8-rail-activity-badge" aria-hidden="true">
              {badgeCounts.pendingApprovals}
            </span>
          )}
        </button>

        <hr className="v8-rail-sep" />

        {spaces.map((sp) => (
          <button
            key={sp.id}
            type="button"
            className={`v8-space-btn ${location.mode === "space" && location.spaceId === sp.id && !activityOpen ? "active" : ""}`}
            data-testid={`v8-rail-space-${sp.id}`}
            data-space={sp.id}
            aria-label={sp.name}
            aria-current={location.mode === "space" && location.spaceId === sp.id && !activityOpen ? "page" : undefined}
            onClick={() => void handleOpenSpaceById(sp.id)}
          >
            {sp.icon?.trim() ? sp.icon.slice(0, 2) : sp.name.slice(0, 2)}
          </button>
        ))}

        <button
          type="button"
          className="v8-space-btn v8-space-add"
          data-testid="v8-rail-create"
          aria-label="新しいスペースを作成"
          disabled={!session?.authenticated}
          onClick={() => setCreateSpaceOpen(true)}
        >
          +
        </button>

        <div className="v8-rail-spacer" />

        <button
          type="button"
          className="v8-rail-util"
          data-testid="v8-rail-theme-cycle"
          aria-label={`テーマ切替 (現在: ${effectiveThemeResult.theme.name})`}
          title={`テーマ切替 (${effectiveThemeResult.theme.name})`}
          onClick={handleCycleTheme}
        >
          {effectiveThemeResult.theme.base === "light"
            ? "☀"
            : effectiveThemeResult.theme.base === "oled"
              ? "●"
              : effectiveThemeResult.theme.base === "high_contrast"
                ? "◐"
                : "☾"}
        </button>

        <button
          type="button"
          className="v8-rail-util"
          data-testid="v8-rail-settings"
          aria-label="設定"
          title="設定"
          onClick={() => setSettingsOpen(true)}
        >
          ⚙
        </button>

        <div
          className="v8-profile-dot"
          data-testid="v8-rail-profile"
          aria-label={session?.authenticated ? `ユーザー ${session.userId?.slice(0, 8)}` : "未認証"}
          title={session?.authenticated ? `User ${session.userId}` : "未認証"}
        >
          {session?.authenticated ? (session.userId?.[0]?.toUpperCase() ?? "U") : "?"}
        </div>
      </nav>

      {/* Home Hover Flyout (UI2-B component) */}
      <HomeFlyout
        open={flyVisible}
        pinned={flyPinned}
        chats={chats}
        activeChatId={location.mode === "home" ? location.chatId : null}
        searchQuery={chatSearch}
        includeArchived={includeArchivedChats}
        onSearchQueryChange={setChatSearch}
        onToggleIncludeArchived={() => setIncludeArchivedChats((v) => !v)}
        onSelectChat={(chatId) => {
          const found = chats.find((c) => c.id === chatId);
          setActivityOpen(false);
          clearScopedTransientSelections();
          setLocation({ mode: "home", chatId, channelId: found?.defaultChannelId ?? null });
          setFlyOpen(false);
          setFlyPinned(false);
          setMobileNavOpen(false);
        }}
        onNewChat={() => {
          setActivityOpen(false);
          clearScopedTransientSelections();
          setLocation({ mode: "home", chatId: null, channelId: null });
          setFlyOpen(false);
          setFlyPinned(false);
          setMobileNavOpen(false);
        }}
        onRenameChat={async (chatId, newTitle) => {
          const found = chats.find((c) => c.id === chatId);
          const updated = await updateChat(apiFetch, chatId, { title: newTitle, expectedRevision: found?.revision });
          setChats((prev) => prev.map((c) => (c.id === chatId ? updated : c)));
          await refreshChats();
        }}
        onTogglePinChat={async (chatId, nextPinned) => {
          const found = chats.find((c) => c.id === chatId);
          const updated = await updateChat(apiFetch, chatId, { pinned: nextPinned, expectedRevision: found?.revision });
          setChats((prev) => prev.map((c) => (c.id === chatId ? updated : c)));
          await refreshChats();
        }}
        onToggleArchiveChat={async (chatId, nextArchived) => {
          const found = chats.find((c) => c.id === chatId);
          const updated = await updateChat(apiFetch, chatId, {
            archived: nextArchived,
            expectedRevision: found?.revision,
          });
          setChats((prev) => prev.map((c) => (c.id === chatId ? updated : c)));
          await refreshChats();
        }}
        onDeleteChat={async (chatId) => {
          await deleteChat(apiFetch, chatId);
          if (location.mode === "home" && location.chatId === chatId) {
            clearScopedTransientSelections();
            setLocation({ mode: "home", chatId: null, channelId: null });
          }
          await refreshChats();
        }}
        onClose={(restoreFocus) => {
          setFlyOpen(false);
          setFlyPinned(false);
          if (restoreFocus) homeBtnRef.current?.focus();
        }}
        onPointerEnterPanel={() => {
          flyHoverRef.current = true;
          clearFlyTimers();
        }}
        onPointerLeavePanel={() => {
          flyHoverRef.current = false;
          scheduleFlyClose();
        }}
      />

      {/* Discord-style Channel Sidebar when Space is active (UI2-B component) */}
      {activeSpace && location.mode === "space" && (
        <ChannelSidebar
          space={activeSpace}
          channels={activeSpaceChannels}
          activeChannelId={location.channelId}
          mobileOpen={mobileNavOpen}
          onSelectChannel={(chId) => {
            setActivityOpen(false);
            clearScopedTransientSelections();
            setLocation({ mode: "space", spaceId: activeSpace.id, channelId: chId });
            setMobileNavOpen(false);
          }}
          onCreateChannel={async (name) => {
            const ch = await createChannel(apiFetch, activeSpace.id, { name });
            const chs = await listChannels(apiFetch, activeSpace.id);
            setChannelsBySpace((prev) => ({ ...prev, [activeSpace.id]: chs }));
            clearScopedTransientSelections();
            setLocation({ mode: "space", spaceId: activeSpace.id, channelId: ch.id });
          }}
          onRenameChannel={async (channelId, name) => {
            const ch = activeSpaceChannels.find((c) => c.id === channelId);
            await apiFetch(`/v1/ui/channels/${encodeURIComponent(channelId)}`, {
              method: "PATCH",
              body: JSON.stringify({ name, expectedRevision: ch?.revision }),
            });
            const chs = await listChannels(apiFetch, activeSpace.id);
            setChannelsBySpace((prev) => ({ ...prev, [activeSpace.id]: chs }));
          }}
          onCloseMobileDrawer={() => setMobileNavOpen(false)}
        />
      )}

      {/* Mobile Drawer Home Fallback when in Home mode */}
      {location.mode === "home" && mobileNavOpen && (
        <nav
          id="v8-channels"
          className="v8-channels mobile-open"
          aria-label="ホーム会話一覧"
          data-testid="v8-channels-home-mobile"
        >
          <div className="v8-chan-top">
            <strong className="v8-chan-space-name">ホーム会話</strong>
            <button
              type="button"
              id="v8-close-nav"
              className="v8-icon-btn v8-touch-target"
              data-testid="v8-close-nav"
              aria-label="戻る"
              onClick={() => setMobileNavOpen(false)}
            >
              ← 戻る
            </button>
          </div>
          <div className="v8-chan-body">
            <button
              type="button"
              className="v8-chan-row"
              onClick={() => {
                setActivityOpen(false);
                clearScopedTransientSelections();
                setLocation({ mode: "home", chatId: null, channelId: null });
                setMobileNavOpen(false);
              }}
            >
              ＋ 新しいチャット
            </button>
            {chats
              .filter((c) => includeArchivedChats || !c.archived)
              .map((c) => (
                <button
                  key={c.id}
                  type="button"
                  className={`v8-chan-row ${location.chatId === c.id ? "selected" : ""}`}
                  onClick={() => {
                    setActivityOpen(false);
                    clearScopedTransientSelections();
                    setLocation({ mode: "home", chatId: c.id, channelId: c.defaultChannelId });
                    setMobileNavOpen(false);
                  }}
                >
                  {c.title}
                </button>
              ))}
          </div>
        </nav>
      )}

      {/* Main Column */}
      <main id="v8-main" className="v8-main" aria-label="メインワークスペース" data-testid="v8-main">
        {/* Non-overridable Trusted Shell Control Bar */}
        <div
          className="v8-trusted-bar"
          role="region"
          aria-label="保護された信頼済みコントロール (Auth / Approval / Stop / Safe-Start)"
          data-testid="v8-trusted-bar"
        >
          <div className="v8-trusted-group">
            <span className="v8-trusted-badge" data-testid="v8-auth-status-badge">
              {session?.authenticated ? "AUTHENTICATED" : "未認証"}
            </span>
            {effectiveSafeMode && (
              <span className="v8-trusted-badge v8-trusted-badge-warn" data-testid="v8-safemode-pill">
                SAFE_MODE
              </span>
            )}
            {emergencyStopped && (
              <span className="v8-trusted-badge v8-trusted-badge-danger" data-testid="v8-stopped-pill">
                EMERGENCY STOP
              </span>
            )}
          </div>

          <div className="v8-trusted-actions">
            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-trusted-approval-btn"
              disabled={!session?.authenticated}
              onClick={() => void handleOpenPendingApprovalFromBar()}
            >
              承認キュー ({badgeCounts.pendingApprovals})
            </button>

            <button
              type="button"
              className={`v8-protected-control v8-protected-stop ${emergencyStopped ? "is-stopped" : ""}`}
              data-testid="v8-trusted-stop-btn"
              onClick={() => void handleTrustedEmergencyStop()}
            >
              {emergencyStopped ? "緊急停止中" : "緊急停止"}
            </button>

            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-trusted-studio-btn"
              disabled={!session?.authenticated}
              onClick={() => setStudioOpen(true)}
            >
              UI Studio
            </button>

            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-trusted-console-btn"
              onClick={() => {
                setConsoleTarget("tasks");
                setConsoleDrawerOpen(true);
              }}
            >
              ツール / Console
            </button>

            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-trusted-settings-btn"
              onClick={() => setSettingsOpen(true)}
            >
              設定
            </button>

            {session?.authenticated && (
              <button
                type="button"
                className="v8-protected-control v8-protected-btn"
                data-testid="v8-trusted-logout-btn"
                disabled={authBusy}
                onClick={() => void handleLogout()}
              >
                ログアウト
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

        {effectiveRecoveryBanner && (
          <div className="v8-safestart-banner" role="alert" data-testid="v8-safestart-banner">
            <span>{effectiveRecoveryBanner}</span>
            <button
              type="button"
              className="v8-protected-control v8-protected-btn"
              data-testid="v8-safestart-reset-btn"
              onClick={handleEmergencyReset}
            >
              Built-in へリセット (Ctrl+Alt+Shift+R)
            </button>
          </div>
        )}

        <header className="v8-header">
          <button
            type="button"
            id="v8-mobile-nav-toggle"
            className="v8-mobile-only v8-pill-btn v8-touch-target"
            data-testid="v8-mobile-nav-toggle"
            aria-label={mobileNavOpen ? "ナビゲーションを閉じる" : "ナビゲーションを開く"}
            aria-expanded={mobileNavOpen}
            aria-controls="v8-rail v8-channels"
            onClick={() => setMobileNavOpen((o) => !o)}
          >
            ☰ メニュー
          </button>

          <div className="v8-head-title">
            <strong data-testid="v8-header-title">{activityOpen ? "アクティビティセンター" : feedTitle}</strong>
            <small>
              {session?.authenticated
                ? `Workspace ${session.workspaceId?.slice(0, 8) ?? "-"} · Model ${selectedModel || "未選択"}`
                : "APIトークンでログインして Spaces V8 を開始してください"}
            </small>
          </div>

          <div className="v8-header-actions">
            <button
              type="button"
              className={`v8-pill-btn v8-touch-target ${rightPanelOpen ? "on" : ""}`}
              data-testid="v8-toggle-right-panel"
              aria-expanded={rightPanelOpen}
              aria-controls="v8-side"
              disabled={!session?.authenticated}
              onClick={() => setRightPanelOpen((o) => !o)}
            >
              詳細パネル
            </button>
          </div>
        </header>

        {bannerMsg && (
          <div className="v8-panel-banner v8-panel-banner-warn" role="status" data-testid="v8-app-banner">
            <span>{bannerMsg}</span>
            <button type="button" className="v8-link-btn" onClick={() => setBannerMsg(null)}>
              閉じる
            </button>
          </div>
        )}

        {/* Auth Gate when unauthenticated */}
        {!session?.authenticated ? (
          <div className="v8-auth-gate" data-testid="v8-auth-gate">
            <div className="v8-auth-card">
              <h2>Spaces V8 認証</h2>
              <p className="v8-muted">
                Cookie セッション (HttpOnly + CSRF) を開始します。認証前には保護された API 通信は一切行われません。
              </p>
              {authError && (
                <div className="v8-panel-banner v8-panel-banner-danger" role="alert" data-testid="v8-auth-error">
                  {authError}
                </div>
              )}
              <form
                className="v8-auth-form"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (authTokenInput.trim()) {
                    void handleLogin(authTokenInput.trim());
                  }
                }}
              >
                <label className="v8-ir-field">
                  <span className="v8-ir-field-label">APIトークン</span>
                  <input
                    type="password"
                    className="v8-ir-input"
                    aria-label="APIトークン"
                    data-testid="v8-login-token-input"
                    value={authTokenInput}
                    onChange={(e) => setAuthTokenInput(e.target.value)}
                    placeholder="aiag_..."
                    autoComplete="off"
                  />
                </label>
                <button
                  type="submit"
                  className="v8-protected-control v8-protected-approve"
                  data-testid="v8-login-submit-btn"
                  disabled={authBusy || !authTokenInput.trim()}
                >
                  {authBusy ? "認証中..." : "セッション開始"}
                </button>
              </form>
            </div>
          </div>
        ) : activityOpen ? (
          <ActivityCenter
            open={activityOpen}
            authenticated={Boolean(session?.authenticated)}
            apiFetch={apiFetch}
            refreshSeq={activityRefreshSeq}
            onClose={() => setActivityOpen(false)}
            onBadgeCountsChange={setBadgeCounts}
            onJumpToOrigin={(item) => void handleJumpFromActivity(item)}
            onOpenApproval={(target) => setApprovalTarget(target)}
          />
        ) : (
          <div className="v8-workspace-body" data-testid="v8-workspace-body">
            <MessageFeed
              scopeKey={location.channelId ?? "home_empty"}
              mode={feedMode}
              title={feedTitle}
              messages={mergedMessages}
              loading={messagesLoading}
              hasMoreOlder={hasMoreOlder}
              loadingOlder={loadingOlder}
              onLoadOlder={() => void loadOlderMessages()}
              proposals={activeProposals}
              onBranchThread={(msg) => {
                setPendingThreadOrigin(msg);
                setRightPanelTab("threads");
                setRightPanelOpen(true);
              }}
              onBranchChannel={
                location.mode === "space"
                  ? async (msg) => {
                      const name = (msg.content.slice(0, 24) || "派生チャンネル").replace(/\s+/g, "-");
                      const ch = await createChannel(apiFetch, location.spaceId, {
                        name,
                        originChannelId: location.channelId,
                        originMessageId: msg.id,
                      });
                      const chs = await listChannels(apiFetch, location.spaceId);
                      setChannelsBySpace((prev) => ({ ...prev, [location.spaceId]: chs }));
                      clearScopedTransientSelections();
                      setLocation({ mode: "space", spaceId: location.spaceId, channelId: ch.id });
                    }
                  : undefined
              }
              onSaveToNote={(msg) => {
                setPendingNoteSource(msg);
                setRightPanelTab("notes");
                setRightPanelOpen(true);
              }}
              onProposeSpace={
                location.channelId
                  ? async (msg) => {
                      const chId = location.channelId!;
                      const res = await createSpaceProposal(apiFetch, chId, {
                        title: msg.content.slice(0, 48) || "新しいスペース提案",
                        description: msg.content.slice(0, 200),
                        messageIds: [msg.id],
                      });
                      setProposalsByChannel((prev) => ({
                        ...prev,
                        [chId]: [res.proposal, ...(prev[chId] ?? []).filter((p) => p.id !== res.proposal.id)],
                      }));
                    }
                  : undefined
              }
              onAcceptProposal={async (proposalId) => {
                const res = await acceptSpaceProposal(apiFetch, proposalId);
                await refreshSpaces();
                if (location.channelId) {
                  setProposalsByChannel((prev) => ({
                    ...prev,
                    [location.channelId!]: (prev[location.channelId!] ?? []).map((p) =>
                      p.id === proposalId ? res.proposal : p,
                    ),
                  }));
                }
                const targetSpaceId = res.space?.id ?? res.createdSpaceId ?? null;
                if (targetSpaceId) {
                  let nextChannelId = res.defaultChannel?.id ?? res.defaultChannelId ?? res.space?.defaultChannelId ?? null;
                  if (res.defaultChannel) {
                    setChannelsBySpace((prev) => ({ ...prev, [targetSpaceId]: [res.defaultChannel!] }));
                  } else {
                    const chs = await listChannels(apiFetch, targetSpaceId).catch(() => []);
                    setChannelsBySpace((prev) => ({ ...prev, [targetSpaceId]: chs }));
                    nextChannelId = nextChannelId ?? chs.find((c) => c.isDefault || c.kind === "main")?.id ?? chs[0]?.id ?? null;
                  }
                  if (nextChannelId) {
                    clearScopedTransientSelections();
                    setLocation({ mode: "space", spaceId: targetSpaceId, channelId: nextChannelId });
                  }
                }
              }}
              onDismissProposal={async (proposalId) => {
                const prop = await dismissSpaceProposal(apiFetch, proposalId);
                if (location.channelId) {
                  setProposalsByChannel((prev) => ({
                    ...prev,
                    [location.channelId!]: (prev[location.channelId!] ?? []).map((p) =>
                      p.id === proposalId ? prop : p,
                    ),
                  }));
                }
              }}
              onActionIntent={(intent: ActionIntentV1) => {
                setBannerMsg(`UI ActionIntent を受信しました: ${intent.actionId}`);
              }}
              onOpenArtifact={(artifactId) => {
                setSelectedArtifactId(artifactId);
                setRightPanelTab("artifacts");
                setRightPanelOpen(true);
              }}
              onOpenTaskExecution={(taskId) => {
                setActiveTaskId(taskId);
                setRightPanelTab("runs");
                setRightPanelOpen(true);
              }}
            />

            <ComposerBox
              draftKey={draftKey}
              draftText={currentDraftText}
              onDraftChange={(k, text) => setDraftsMap((prev) => ({ ...prev, [k]: text }))}
              selectedModel={selectedModel}
              onSelectModel={setSelectedModel}
              models={models}
              gatewayConnected={gatewayConnected}
              attachments={currentAttachments}
              multimodalEnabled={multimodalEnabled}
              multimodalDisabledReason={multimodalDisabledReason}
              onAddFiles={handleAddFiles}
              onRetryAttachment={handleRetryAttachment}
              onCancelAttachment={handleCancelAttachment}
              onRemoveAttachment={handleRemoveAttachment}
              sending={sendingMessage}
              centered={feedMode === "home_empty" && mergedMessages.length === 0}
              placeholder="メッセージを入力..."
              onSubmit={handleSubmitComposer}
            />
          </div>
        )}
      </main>

      {/* Collapsible 4-tab + Extensions Right Panel */}
      <WorkspaceRightPanel
        key={`right-panel-${authEpoch}:${session?.tenantId ?? ""}:${session?.userId ?? ""}:${session?.workspaceId ?? ""}`}
        open={Boolean(session?.authenticated) && rightPanelOpen}
        activeTab={rightPanelTab}
        authenticated={Boolean(session?.authenticated)}
        apiFetch={apiFetch}
        location={location}
        activeTaskId={activeTaskId}
        selectedModel={selectedModel}
        selectedArtifactId={selectedArtifactId}
        selectedThreadId={selectedThreadId}
        pendingThreadOrigin={pendingThreadOrigin}
        pendingNoteSource={pendingNoteSource}
        refreshSeq={rightPanelRefreshSeq}
        activeWidgetReleases={studioState?.activeWidgetReleases ?? []}
        safeMode={effectiveSafeMode || emergencyStudioDisabled}
        revocationEpoch={studioState?.revocationEpoch ?? 0}
        onQuarantineWidget={handleQuarantineWidget}
        onActionIntent={(intent: ActionIntentV1) => {
          setBannerMsg(`UI ActionIntent を受信しました: ${intent.actionId}`);
        }}
        onSelectTab={setRightPanelTab}
        onClose={() => setRightPanelOpen(false)}
        onSelectThreadId={setSelectedThreadId}
        onClearPendingThreadOrigin={() => setPendingThreadOrigin(null)}
        onClearPendingNoteSource={() => setPendingNoteSource(null)}
        onOpenApproval={(target) => setApprovalTarget(target)}
        onOpenConsoleTool={(tool) => {
          setConsoleTarget(tool);
          setConsoleDrawerOpen(true);
        }}
        onTaskUpdated={handleTaskUpdated}
      />

      {/* Create Space Modal */}
      {createSpaceOpen && (
        <div
          className="v8-dialog-backdrop"
          data-testid="v8-create-space-backdrop"
          onClick={() => setCreateSpaceOpen(false)}
        >
          <div
            className="v8-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-create-space-title"
            data-testid="v8-create-space-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-create-space-title">新しいスペースを作成</h2>
              <button type="button" className="v8-icon-btn" onClick={() => setCreateSpaceOpen(false)}>
                ✕
              </button>
            </div>
            <label className="v8-ir-field">
              <span className="v8-ir-field-label">スペース名</span>
              <input
                type="text"
                className="v8-ir-input"
                data-testid="v8-create-space-name"
                value={newSpaceName}
                onChange={(e) => setNewSpaceName(e.target.value)}
                placeholder="例: Travel Planning"
              />
            </label>
            <label className="v8-ir-field">
              <span className="v8-ir-field-label">アイコン (任意)</span>
              <input
                type="text"
                className="v8-ir-input"
                data-testid="v8-create-space-icon"
                value={newSpaceIcon}
                onChange={(e) => setNewSpaceIcon(e.target.value)}
                placeholder="例: ✈"
              />
            </label>
            <label className="v8-ir-field">
              <span className="v8-ir-field-label">説明 (任意)</span>
              <textarea
                rows={2}
                className="v8-ir-input"
                data-testid="v8-create-space-desc"
                value={newSpaceDesc}
                onChange={(e) => setNewSpaceDesc(e.target.value)}
              />
            </label>
            <div className="v8-dialog-foot">
              <button type="button" className="v8-pill-btn" onClick={() => setCreateSpaceOpen(false)}>
                キャンセル
              </button>
              <button
                type="button"
                className="v8-send-btn"
                data-testid="v8-create-space-submit"
                disabled={!newSpaceName.trim()}
                onClick={() => void handleCreateSpaceSubmit()}
              >
                作成
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Trusted Approval Dialog */}
      <TrustedApprovalDialog
        open={approvalTarget !== null}
        target={approvalTarget}
        apiFetch={apiFetch}
        onClose={() => setApprovalTarget(null)}
        onReconciled={() => {
          setActivityRefreshSeq((s) => s + 1);
          setRightPanelRefreshSeq((s) => s + 1);
          void refreshActivityBadges();
        }}
      />

      {/* Settings Modal (UI2-B component) */}
      <SettingsModal
        open={settingsOpen}
        session={session}
        apiFetch={apiFetch}
        themeId={builtInThemeId}
        safeMode={effectiveSafeMode || emergencyStudioDisabled}
        activeCustomThemeName={studioState?.activeThemeRelease?.title ?? null}
        onSelectTheme={handleSelectTheme}
        onEmergencyResetTheme={handleEmergencyReset}
        onToggleSafeMode={handleToggleSafeMode}
        onOpenStudio={() => {
          setSettingsOpen(false);
          setStudioOpen(true);
        }}
        onOpenClassicMode={onSwitchToClassic}
        onOpenConsoleTool={(tool) => {
          setSettingsOpen(false);
          setConsoleTarget(tool);
          setConsoleDrawerOpen(true);
        }}
        onLogin={handleLogin}
        onLogout={handleLogout}
        onRefreshSession={refreshSession}
        onClose={() => setSettingsOpen(false)}
      />

      {/* AI Customization Studio & Marketplace Lifecycle Modal */}
      <CustomizationStudioModal
        key={`studio-${authEpoch}:${session?.tenantId ?? ""}:${session?.userId ?? ""}:${session?.workspaceId ?? ""}`}
        open={studioOpen}
        authenticated={Boolean(session?.authenticated)}
        apiFetch={apiFetch}
        studioState={studioState}
        releases={studioReleases}
        currentTheme={effectiveThemeResult.theme}
        safeMode={effectiveSafeMode || emergencyStudioDisabled}
        currentSpaceName={activeSpace?.name ?? null}
        recentMessages={messages.map((m) => ({ content: m.content }))}
        onRefreshStudio={refreshStudio}
        onSendEphemeralReply={
          location.channelId
            ? async (replyText, surface) => {
                const targetChId = location.channelId!;
                const studioRes = await postStudioReply(apiFetch, targetChId, {
                  content: replyText,
                  uiSurface: surface,
                });
                if (activeChannelIdRef.current === targetChId) {
                  setMessages((prev) => mergeMessagesById(prev, [studioRes.message]));
                }
              }
            : undefined
        }
        onClose={() => setStudioOpen(false)}
      />

      {/* Console & Harness Tool Drawer */}
      <ConsoleToolDrawer
        open={consoleDrawerOpen}
        target={consoleTarget}
        session={session}
        authBusy={authBusy}
        apiFetch={apiFetch}
        apiFetchWithStatus={apiFetchWithStatus}
        onSelectTarget={setConsoleTarget}
        onSharedSessionChange={applyAuthenticatedSession}
        onLogin={handleLogin}
        onLogout={handleLogout}
        onRefreshSession={refreshSession}
        onClose={() => setConsoleDrawerOpen(false)}
      />
    </div>
  );
}
