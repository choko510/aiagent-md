import { Component, type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  type ApiClient,
  type BrowserSessionItem,
  type FullTaskView,
  type GeneratedArtifactPreviewResponse,
  registerObjectUrl,
  revokeObjectUrl,
} from "../api/client";
import BrowserLiveObservationPanel from "../components/BrowserLiveObservationPanel";
import SafeMarkdown from "../components/SafeMarkdown";
import SurfaceRenderer from "../ui-engine/SurfaceRenderer";
import type { ActionIntentV1 } from "../ui-engine/types";
import {
  controlTask,
  createNote,
  createThread,
  deleteNote,
  fetchFullTask,
  fetchThreadMessages,
  listArtifacts,
  listNotes,
  listThreads,
  postThreadMessage,
  streamChannelMessages,
} from "./api";
import { mergeMessagesById } from "./messageMerge";
import type {
  ActiveLocation,
  ApprovalDialogTarget,
  ConsoleToolTarget,
  RightPanelTab,
  SseConnectionState,
  TaskExecutionEventItem,
  UiActiveRunStreamDto,
  UiArtifactProjection,
  UiMessageDto,
  UiNoteDto,
  UiThreadDto,
} from "./contracts";
import type { StudioReleaseDto } from "./studio/contracts";
import { evaluateWidgetSurfaceWithQuarantine } from "./studio/lkgManager";

class WidgetErrorBoundary extends Component<
  { releaseId: string; onCrash: (releaseId: string, reason: string) => void; children: ReactNode },
  { crashed: boolean; message: string | null }
> {
  constructor(props: { releaseId: string; onCrash: (releaseId: string, reason: string) => void; children: ReactNode }) {
    super(props);
    this.state = { crashed: false, message: null };
  }

  static getDerivedStateFromError(error: Error): { crashed: boolean; message: string } {
    return { crashed: true, message: error.message || "Widget render error" };
  }

  override componentDidCatch(error: Error): void {
    this.props.onCrash(this.props.releaseId, error.message || "Widget render error");
  }

  override componentDidUpdate(prevProps: { releaseId: string }): void {
    if (prevProps.releaseId !== this.props.releaseId && this.state.crashed) {
      this.setState({ crashed: false, message: null });
    }
  }

  override render(): ReactNode {
    if (this.state.crashed) {
      return (
        <div
          className="v8-panel-banner v8-panel-banner-warn"
          role="alert"
          data-testid={`v8-studio-widget-blocked-${this.props.releaseId}`}
        >
          ウィジェット描画エラーにより隔離されました: {this.state.message}
        </div>
      );
    }
    return this.props.children;
  }
}

export type WorkspaceRightPanelProps = {
  open: boolean;
  activeTab: RightPanelTab;
  authenticated: boolean;
  apiFetch: ApiClient;
  location: ActiveLocation;
  activeTaskId: string | null;
  selectedModel: string;
  selectedArtifactId?: string | null;
  selectedThreadId?: string | null;
  pendingThreadOrigin?: UiMessageDto | null;
  pendingNoteSource?: UiMessageDto | null;
  refreshSeq?: number;
  activeWidgetReleases?: readonly StudioReleaseDto[];
  safeMode?: boolean;
  revocationEpoch?: number;
  onQuarantineWidget?: (releaseId: string, reason: string) => void;
  onActionIntent?: (intent: ActionIntentV1) => void;
  onSelectTab: (tab: RightPanelTab) => void;
  onClose: () => void;
  onSelectThreadId?: (threadId: string | null) => void;
  onClearPendingThreadOrigin?: () => void;
  onClearPendingNoteSource?: () => void;
  onOpenApproval: (target: ApprovalDialogTarget) => void;
  onOpenConsoleTool: (tool: ConsoleToolTarget) => void;
  onTaskUpdated?: () => void;
};

const TERMINAL_STATES = new Set(["SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "BUDGET_EXHAUSTED"]);
const MAX_EVENTS = 200;
const REDACTED_KEYS = new Set([
  "thinking",
  "internalreasoning",
  "chainofthought",
  "rawarguments",
  "cookies",
  "cookie",
  "password",
  "secret",
  "token",
  "accesstoken",
  "apikey",
  "authorization",
]);

function sanitizeEventPayload(val: unknown, depth = 0): unknown {
  if (depth > 4) return "[nested]";
  if (val === null || typeof val !== "object") return val;
  if (Array.isArray(val)) return val.slice(0, 20).map((x) => sanitizeEventPayload(x, depth + 1));
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
    if (REDACTED_KEYS.has(k.toLowerCase())) continue;
    out[k] = sanitizeEventPayload(v, depth + 1);
  }
  return out;
}

type PreviewState =
  | { status: "idle" }
  | { status: "loading"; artifactId: string }
  | { status: "auth_denied"; artifactId: string; code: string }
  | { status: "unsupported"; artifactId: string; reason: string }
  | { status: "error"; artifactId: string; code: string }
  | { status: "image"; artifactId: string; title: string; objectUrl: string }
  | { status: "html_sandbox"; artifactId: string; title: string; html: string }
  | { status: "structured"; artifactId: string; title: string; data: unknown }
  | { status: "multimodal_chunks"; artifactId: string; title: string; chunks: Array<{ text: string }> };

function parseSseFrames(
  chunk: string,
  bufRef: { buf: string },
  seenOffsets: Set<number>,
  eventsAcc: TaskExecutionEventItem[],
  flushTrailing = false,
): { added: number; maxOffset: number; truncated: number } {
  bufRef.buf += chunk;
  const parts = bufRef.buf.split(/\r?\n\r?\n/);
  bufRef.buf = flushTrailing ? "" : (parts.pop() ?? "");
  let added = 0;
  let maxOffset = 0;
  let truncated = 0;

  for (const frame of parts) {
    const trimmed = frame.trim();
    if (!trimmed) continue;
    let idStr = "";
    let eventKind = "";
    const dataLines: string[] = [];
    for (const ln of trimmed.split(/\r?\n/)) {
      if (ln.startsWith(":")) continue;
      if (ln.startsWith("id:")) idStr = ln.slice(3).trim();
      else if (ln.startsWith("event:")) eventKind = ln.slice(6).trim();
      else if (ln.startsWith("data:")) dataLines.push(ln.slice(5).trim());
    }
    const rawData = dataLines.join("\n");
    if (!rawData && !eventKind) continue;

    let offset = Number(idStr);
    let item: TaskExecutionEventItem = {
      id: `ev-${idStr || Date.now()}`,
      kind: eventKind || "event",
      offset: Number.isFinite(offset) ? offset : 0,
      occurredAt: "",
      payload: { raw: rawData.slice(0, 240) },
    };

    if (rawData) {
      try {
        const parsed = JSON.parse(rawData) as {
          id?: string;
          kind?: string;
          offset?: number;
          occurredAt?: string;
          payload?: Record<string, unknown>;
        };
        if (typeof parsed.offset === "number" && Number.isFinite(parsed.offset)) {
          offset = parsed.offset;
        }
        const safePayload = sanitizeEventPayload(parsed.payload ?? parsed) as Record<string, unknown>;
        item = {
          id: parsed.id ?? `ev-${Number.isFinite(offset) ? offset : Date.now()}`,
          kind: parsed.kind || eventKind || "event",
          offset: Number.isFinite(offset) ? offset : 0,
          occurredAt: parsed.occurredAt ?? "",
          payload: safePayload,
        };
      } catch {
        // Keep raw safe fallback item
      }
    }

    if (Number.isFinite(item.offset) && item.offset > 0) {
      if (seenOffsets.has(item.offset)) continue;
      seenOffsets.add(item.offset);
      if (item.offset > maxOffset) maxOffset = item.offset;
    }

    // Out-of-order guard: insert in ascending offset order
    const insertIdx = eventsAcc.findIndex((existing) => existing.offset > item.offset && item.offset > 0);
    if (insertIdx === -1) {
      eventsAcc.push(item);
    } else {
      eventsAcc.splice(insertIdx, 0, item);
    }
    added += 1;
  }

  if (eventsAcc.length > MAX_EVENTS) {
    truncated = eventsAcc.length - MAX_EVENTS;
    eventsAcc.splice(0, truncated);
  }

  return { added, maxOffset, truncated };
}

export default function WorkspaceRightPanel({
  open,
  activeTab,
  authenticated,
  apiFetch,
  location,
  activeTaskId,
  selectedModel,
  selectedArtifactId = null,
  selectedThreadId: controlledThreadId = null,
  pendingThreadOrigin = null,
  pendingNoteSource = null,
  refreshSeq = 0,
  activeWidgetReleases = [],
  safeMode = false,
  revocationEpoch = 0,
  onQuarantineWidget,
  onActionIntent,
  onSelectTab,
  onClose,
  onSelectThreadId,
  onClearPendingThreadOrigin,
  onClearPendingNoteSource,
  onOpenApproval,
  onOpenConsoleTool,
  onTaskUpdated,
}: WorkspaceRightPanelProps) {
  const scopeEpochRef = useRef(0);
  const taskEpochRef = useRef(0);
  const taskAbortRef = useRef<AbortController | null>(null);
  const threadStreamEpochRef = useRef(0);
  const threadStreamAbortRef = useRef<AbortController | null>(null);
  const activeThreadIdRef = useRef<string | null>(null);
  const seenThreadChunkIdsRef = useRef<Set<string>>(new Set());
  const threadFetchSeqRef = useRef(0);
  const threadOlderFetchSeqRef = useRef(0);
  const threadNextBeforeCursorRef = useRef<string | null>(null);
  const threadHasMoreOlderRef = useRef(false);
  const threadLoadingOlderRef = useRef(false);
  const threadHasLoadedOlderRef = useRef(false);
  const threadFeedRef = useRef<HTMLDivElement | null>(null);
  const threadPrevScrollHeightRef = useRef(0);
  const threadPrevFirstIdRef = useRef<string | null>(null);
  const threadPrevLastIdRef = useRef<string | null>(null);
  const threadPrevLenRef = useRef(0);
  const threadPrevScopeRef = useRef<string | null>(null);
  const threadNearBottomRef = useRef(true);
  const previewObjectUrlRef = useRef<string | null>(null);
  const onTaskUpdatedRef = useRef(onTaskUpdated);
  onTaskUpdatedRef.current = onTaskUpdated;

  const locationKey =
    location.mode === "home"
      ? `home:${location.chatId ?? ""}:${location.channelId ?? ""}`
      : `space:${location.spaceId}:${location.channelId}`;

  // Threads state
  const [threads, setThreads] = useState<UiThreadDto[]>([]);
  const [localThreadId, setLocalThreadId] = useState<string | null>(null);
  const activeThreadId = controlledThreadId ?? localThreadId;
  activeThreadIdRef.current = activeThreadId;
  const [threadMessages, setThreadMessages] = useState<UiMessageDto[]>([]);
  const [streamingThreadMessages, setStreamingThreadMessages] = useState<UiMessageDto[]>([]);
  const [threadHasMoreOlder, setThreadHasMoreOlder] = useState(false);
  const [threadLoadingOlder, setThreadLoadingOlder] = useState(false);
  threadHasMoreOlderRef.current = threadHasMoreOlder;
  const [newThreadTitle, setNewThreadTitle] = useState("");
  const [threadReply, setThreadReply] = useState("");
  const [threadsLoading, setThreadsLoading] = useState(false);

  // Notes state
  const [notes, setNotes] = useState<UiNoteDto[]>([]);
  const [noteTitle, setNoteTitle] = useState("");
  const [noteBody, setNoteBody] = useState("");
  const [noteShareScope, setNoteShareScope] = useState<"private" | "space" | "channel">("private");
  const [notesLoading, setNotesLoading] = useState(false);

  // Artifacts state
  const [artifacts, setArtifacts] = useState<UiArtifactProjection[]>([]);
  const [artifactsLoading, setArtifactsLoading] = useState(false);
  const [previewState, setPreviewState] = useState<PreviewState>({ status: "idle" });

  // Runs & SSE state
  const [taskDetail, setTaskDetail] = useState<FullTaskView | null>(null);
  const [sseState, setSseState] = useState<SseConnectionState>("idle");
  const [sseEvents, setSseEvents] = useState<TaskExecutionEventItem[]>([]);
  const [sseTruncated, setSseTruncated] = useState(0);
  const [runsLoading, setRunsLoading] = useState(false);
  const [browserSessions, setBrowserSessions] = useState<BrowserSessionItem[]>([]);
  const [browserUnavailableReason, setBrowserUnavailableReason] = useState<string | null>(null);

  const [panelError, setPanelError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showExtensionsTab, setShowExtensionsTab] = useState(false);
  const reportedQuarantinesRef = useRef<Set<string>>(new Set());

  const evaluatedWidgets = useMemo(
    () =>
      activeWidgetReleases.map((release) => ({
        release,
        evaluation: evaluateWidgetSurfaceWithQuarantine(release, safeMode, revocationEpoch),
      })),
    [activeWidgetReleases, safeMode, revocationEpoch],
  );

  useEffect(() => {
    if (!authenticated) {
      reportedQuarantinesRef.current.clear();
      setShowExtensionsTab(false);
    }
  }, [authenticated]);

  useEffect(() => {
    if (!authenticated || !onQuarantineWidget) return;
    for (const { release, evaluation } of evaluatedWidgets) {
      const shouldQuarantine =
        evaluation.quarantined ||
        (!evaluation.allowed &&
          !safeMode &&
          Boolean(evaluation.reason) &&
          evaluation.reason !== "SAFE_MODE_ACTIVE");
      if (shouldQuarantine && !reportedQuarantinesRef.current.has(release.id)) {
        reportedQuarantinesRef.current.add(release.id);
        onQuarantineWidget(release.id, evaluation.reason ?? "Widget surface validation rejected");
      }
    }
  }, [authenticated, evaluatedWidgets, onQuarantineWidget, safeMode]);

  const revokePreviewUrl = useCallback(() => {
    if (previewObjectUrlRef.current) {
      revokeObjectUrl(previewObjectUrlRef.current);
      previewObjectUrlRef.current = null;
    }
  }, []);

  // Immediately clear stale scoped data when location or auth changes
  useEffect(() => {
    scopeEpochRef.current += 1;
    taskEpochRef.current += 1;
    threadStreamEpochRef.current += 1;
    threadFetchSeqRef.current += 1;
    threadOlderFetchSeqRef.current += 1;
    threadNextBeforeCursorRef.current = null;
    threadHasMoreOlderRef.current = false;
    threadLoadingOlderRef.current = false;
    threadHasLoadedOlderRef.current = false;
    taskAbortRef.current?.abort();
    threadStreamAbortRef.current?.abort();
    threadStreamAbortRef.current = null;
    activeThreadIdRef.current = null;
    seenThreadChunkIdsRef.current.clear();
    revokePreviewUrl();
    setThreads([]);
    setLocalThreadId(null);
    setThreadMessages([]);
    setStreamingThreadMessages([]);
    setThreadHasMoreOlder(false);
    setThreadLoadingOlder(false);
    setNewThreadTitle("");
    setThreadReply("");
    setNotes([]);
    setNoteTitle("");
    setNoteBody("");
    setNoteShareScope("private");
    setArtifacts([]);
    setPreviewState({ status: "idle" });
    setPanelError(null);
    setSseEvents([]);
    setSseTruncated(0);
    setSseState("idle");
    if (!authenticated) {
      setTaskDetail(null);
      setBrowserSessions([]);
      setBrowserUnavailableReason(null);
    }
  }, [locationKey, authenticated, revokePreviewUrl]);

  useEffect(() => () => {
    taskAbortRef.current?.abort();
    threadStreamAbortRef.current?.abort();
    revokePreviewUrl();
  }, [revokePreviewUrl]);

  // Seed thread or note draft from message actions
  useEffect(() => {
    if (pendingThreadOrigin) {
      setNewThreadTitle(pendingThreadOrigin.content.slice(0, 60) || "新しいスレッド");
    }
  }, [pendingThreadOrigin]);

  useEffect(() => {
    if (pendingNoteSource) {
      setNoteTitle(pendingNoteSource.content.slice(0, 48) || "メッセージメモ");
      setNoteBody(pendingNoteSource.content);
    }
  }, [pendingNoteSource]);

  const noteAndArtifactScope = useMemo<{
    scopeKind: "personal_chat" | "space" | "channel" | "thread";
    scopeId: string;
  } | null>(() => {
    if (location.mode === "home") {
      if (!location.chatId) return null;
      return { scopeKind: "personal_chat", scopeId: location.chatId };
    }
    return { scopeKind: "channel", scopeId: location.channelId };
  }, [location]);

  const loadThreads = useCallback(async () => {
    if (!authenticated || !location.channelId) {
      setThreads([]);
      return;
    }
    const myEpoch = scopeEpochRef.current;
    setThreadsLoading(true);
    setPanelError(null);
    try {
      const list = await listThreads(apiFetch, location.channelId);
      if (scopeEpochRef.current !== myEpoch) return;
      setThreads(list);
    } catch (err) {
      if (scopeEpochRef.current !== myEpoch) return;
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      if (scopeEpochRef.current === myEpoch) setThreadsLoading(false);
    }
  }, [apiFetch, authenticated, location.channelId]);

  const startThreadStream = useCallback(
    async (
      channelId: string,
      threadId: string,
      taskId: string | null,
      seedRuns?: readonly UiActiveRunStreamDto[],
    ) => {
      if (!authenticated) return;
      const myScopeEpoch = scopeEpochRef.current;
      const myStreamEpoch = ++threadStreamEpochRef.current;
      threadStreamAbortRef.current?.abort();
      const ctrl = new AbortController();
      threadStreamAbortRef.current = ctrl;
      seenThreadChunkIdsRef.current.clear();

      const pendingRunIds = new Set<string>();
      const finalizedRunIds = new Set<string>();
      if (seedRuns && seedRuns.length > 0) {
        const nowIso = new Date().toISOString();
        for (const r of seedRuns) {
          pendingRunIds.add(r.runId);
          for (const cid of r.chunkIds ?? []) {
            seenThreadChunkIdsRef.current.add(cid);
          }
        }
        setStreamingThreadMessages(
          seedRuns.map((r) => ({
            id: `stream-${r.runId}`,
            spaceId: "",
            channelId,
            threadId,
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
        scopeEpochRef.current !== myScopeEpoch ||
        threadStreamEpochRef.current !== myStreamEpoch ||
        activeThreadIdRef.current !== threadId;

      const isComplete = () => finalizedRunIds.size > 0 && pendingRunIds.size === 0;

      let afterSeq = 0;
      let afterCursor: string | null =
        seedRuns && seedRuns.length === 1 ? (seedRuns[0].nextCursor ?? null) : null;
      for (let attempt = 0; attempt < 15 && !isStale() && !isComplete(); attempt += 1) {
        try {
          const res = await streamChannelMessages(channelId, {
            threadId,
            taskId,
            afterSeq,
            afterCursor,
            follow: true,
            maxPolls: 40,
            signal: ctrl.signal,
            onDelta: (ev) => {
              if (isStale() || !ev.runId) return;
              if (ev.chunkId) {
                if (seenThreadChunkIdsRef.current.has(ev.chunkId)) return;
                seenThreadChunkIdsRef.current.add(ev.chunkId);
              }
              if (!taskId && !finalizedRunIds.has(ev.runId)) {
                pendingRunIds.add(ev.runId);
              }
              setStreamingThreadMessages((prev) => {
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
                    channelId,
                    threadId,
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
              setStreamingThreadMessages((prev) => prev.filter((m) => m.runId !== finalMsg.runId));
              setThreadMessages((prev) => mergeMessagesById(prev, [finalMsg]));
              onTaskUpdatedRef.current?.();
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
            const refreshed = await fetchThreadMessages(apiFetch, threadId, { limit: 50 });
            if (isStale()) break;
            setThreadMessages((prev) => mergeMessagesById(prev, refreshed.items));
            if (!threadHasLoadedOlderRef.current) {
              setThreadHasMoreOlder(refreshed.pageInfo.hasMoreOlder);
              threadNextBeforeCursorRef.current = refreshed.pageInfo.nextBeforeCursor;
            }
            if (refreshed.activeRuns.length === 0) {
              pendingRunIds.clear();
              setStreamingThreadMessages([]);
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
    [apiFetch, authenticated],
  );

  const loadThreadMsgs = useCallback(
    async (threadId: string, opts?: { preserveOlder?: boolean }) => {
      if (!authenticated) return null;
      const preserveOlder = Boolean(opts?.preserveOlder && activeThreadIdRef.current === threadId);
      activeThreadIdRef.current = threadId;
      const myEpoch = scopeEpochRef.current;
      const myFetchSeq = ++threadFetchSeqRef.current;
      if (!preserveOlder) {
        threadOlderFetchSeqRef.current += 1;
        threadNextBeforeCursorRef.current = null;
        threadHasMoreOlderRef.current = false;
        threadLoadingOlderRef.current = false;
        threadHasLoadedOlderRef.current = false;
        setThreadHasMoreOlder(false);
        setThreadLoadingOlder(false);
      }
      threadStreamEpochRef.current += 1;
      threadStreamAbortRef.current?.abort();
      threadStreamAbortRef.current = null;
      seenThreadChunkIdsRef.current.clear();
      setStreamingThreadMessages([]);
      try {
        const res = await fetchThreadMessages(apiFetch, threadId, { limit: 50 });
        if (
          scopeEpochRef.current !== myEpoch ||
          threadFetchSeqRef.current !== myFetchSeq ||
          activeThreadIdRef.current !== threadId
        ) {
          return null;
        }
        if (preserveOlder) {
          setThreadMessages((prev) => mergeMessagesById(prev, res.items));
          if (!threadHasLoadedOlderRef.current) {
            setThreadHasMoreOlder(res.pageInfo.hasMoreOlder);
            threadNextBeforeCursorRef.current = res.pageInfo.nextBeforeCursor;
          }
        } else {
          setThreadMessages(res.items);
          setThreadHasMoreOlder(res.pageInfo.hasMoreOlder);
          threadNextBeforeCursorRef.current = res.pageInfo.nextBeforeCursor;
        }
        if (res.activeRuns.length > 0 && location.channelId) {
          void startThreadStream(
            location.channelId,
            threadId,
            res.activeRuns.length === 1 ? res.activeRuns[0].taskId : null,
            res.activeRuns,
          );
        } else {
          setStreamingThreadMessages([]);
        }
        return res;
      } catch (err) {
        if (
          scopeEpochRef.current !== myEpoch ||
          threadFetchSeqRef.current !== myFetchSeq ||
          activeThreadIdRef.current !== threadId
        ) {
          return null;
        }
        setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
        return null;
      }
    },
    [apiFetch, authenticated, location.channelId, startThreadStream],
  );

  const loadOlderThreadMsgs = useCallback(async () => {
    const threadId = activeThreadIdRef.current;
    if (!authenticated || !threadId) return;
    if (threadLoadingOlderRef.current || !threadHasMoreOlderRef.current) return;
    const beforeCursor = threadNextBeforeCursorRef.current;
    if (!beforeCursor) return;

    const myEpoch = scopeEpochRef.current;
    const myScopeSeq = threadFetchSeqRef.current;
    const myOlderSeq = ++threadOlderFetchSeqRef.current;
    threadLoadingOlderRef.current = true;
    setThreadLoadingOlder(true);
    try {
      const res = await fetchThreadMessages(apiFetch, threadId, { limit: 50, before: beforeCursor });
      if (
        scopeEpochRef.current !== myEpoch ||
        threadFetchSeqRef.current !== myScopeSeq ||
        threadOlderFetchSeqRef.current !== myOlderSeq ||
        activeThreadIdRef.current !== threadId
      ) {
        return;
      }
      threadHasLoadedOlderRef.current = true;
      if (res.items.length > 0) {
        setThreadMessages((prev) => mergeMessagesById(prev, res.items));
      }
      setThreadHasMoreOlder(res.pageInfo.hasMoreOlder);
      threadNextBeforeCursorRef.current = res.pageInfo.nextBeforeCursor;
    } catch (err) {
      if (
        scopeEpochRef.current === myEpoch &&
        threadFetchSeqRef.current === myScopeSeq &&
        threadOlderFetchSeqRef.current === myOlderSeq &&
        activeThreadIdRef.current === threadId
      ) {
        setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
      }
    } finally {
      if (
        scopeEpochRef.current === myEpoch &&
        threadFetchSeqRef.current === myScopeSeq &&
        threadOlderFetchSeqRef.current === myOlderSeq &&
        activeThreadIdRef.current === threadId
      ) {
        threadLoadingOlderRef.current = false;
        setThreadLoadingOlder(false);
      }
    }
  }, [apiFetch, authenticated]);

  const loadScopedNotes = useCallback(async () => {
    if (!authenticated || !noteAndArtifactScope) {
      setNotes([]);
      return;
    }
    const myEpoch = scopeEpochRef.current;
    setNotesLoading(true);
    setPanelError(null);
    try {
      const list = await listNotes(apiFetch, noteAndArtifactScope.scopeKind, noteAndArtifactScope.scopeId);
      if (scopeEpochRef.current !== myEpoch) return;
      setNotes(list);
    } catch (err) {
      if (scopeEpochRef.current !== myEpoch) return;
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      if (scopeEpochRef.current === myEpoch) setNotesLoading(false);
    }
  }, [apiFetch, authenticated, noteAndArtifactScope]);

  const loadScopedArtifacts = useCallback(async () => {
    if (!authenticated || !noteAndArtifactScope) {
      setArtifacts([]);
      return;
    }
    const myEpoch = scopeEpochRef.current;
    setArtifactsLoading(true);
    setPanelError(null);
    try {
      const list = await listArtifacts(apiFetch, noteAndArtifactScope.scopeKind, noteAndArtifactScope.scopeId);
      if (scopeEpochRef.current !== myEpoch) return;
      setArtifacts(list);
    } catch (err) {
      if (scopeEpochRef.current !== myEpoch) return;
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      if (scopeEpochRef.current === myEpoch) setArtifactsLoading(false);
    }
  }, [apiFetch, authenticated, noteAndArtifactScope]);

  const openArtifactPreview = useCallback(
    async (artifact: UiArtifactProjection) => {
      if (!authenticated) return;
      const myEpoch = scopeEpochRef.current;
      revokePreviewUrl();
      setPreviewState({ status: "loading", artifactId: artifact.id });

      try {
        const artKind = String(artifact.artifactKind);
        if (artKind === "generated") {
          const res = await apiFetch<GeneratedArtifactPreviewResponse>(
            `/v1/artifacts/generated/${encodeURIComponent(artifact.id)}/preview`,
          );
          if (scopeEpochRef.current !== myEpoch) return;
          if (!res.preview.available) {
            setPreviewState({
              status: "unsupported",
              artifactId: artifact.id,
              reason: res.preview.reason ?? "PREVIEW_UNAVAILABLE",
            });
            return;
          }
          if (res.preview.kind === "image" && res.preview.downloadUrl) {
            const imgRes = await fetch(res.preview.downloadUrl, { credentials: "include" });
            if (scopeEpochRef.current !== myEpoch) return;
            if (imgRes.status === 401 || imgRes.status === 403) {
              setPreviewState({ status: "auth_denied", artifactId: artifact.id, code: `HTTP_${imgRes.status}` });
              return;
            }
            if (!imgRes.ok) {
              setPreviewState({ status: "error", artifactId: artifact.id, code: `HTTP_${imgRes.status}` });
              return;
            }
            const blob = await imgRes.blob();
            if (scopeEpochRef.current !== myEpoch) return;
            const objUrl = registerObjectUrl(URL.createObjectURL(blob));
            previewObjectUrlRef.current = objUrl;
            setPreviewState({ status: "image", artifactId: artifact.id, title: artifact.title, objectUrl: objUrl });
            return;
          }
          if (res.preview.kind === "html_sandbox" && res.preview.html) {
            // Never inject raw HTML into main DOM; render strictly in sandboxed iframe.
            setPreviewState({
              status: "html_sandbox",
              artifactId: artifact.id,
              title: artifact.title,
              html: res.preview.html,
            });
            return;
          }
          if (res.preview.kind === "structured_summary" && res.preview.structured) {
            setPreviewState({
              status: "structured",
              artifactId: artifact.id,
              title: artifact.title,
              data: res.preview.structured,
            });
            return;
          }
          setPreviewState({
            status: "unsupported",
            artifactId: artifact.id,
            reason: res.preview.reason ?? "UNSUPPORTED_PREVIEW_KIND",
          });
          return;
        }

        if (artKind === "multimodal" || artKind === "mmi") {
          const [detail, ctx] = await Promise.all([
            apiFetch<Record<string, unknown>>(`/v1/multimodal/artifacts/${encodeURIComponent(artifact.id)}`),
            apiFetch<{ chunks?: Array<{ text: string }> }>(
              `/v1/multimodal/artifacts/${encodeURIComponent(artifact.id)}/context?limit=6`,
            ).catch(() => ({ chunks: [] })),
          ]);
          if (scopeEpochRef.current !== myEpoch) return;
          const chunks = ctx.chunks ?? [];
          if (chunks.length > 0) {
            setPreviewState({
              status: "multimodal_chunks",
              artifactId: artifact.id,
              title: artifact.title,
              chunks,
            });
          } else {
            setPreviewState({
              status: "structured",
              artifactId: artifact.id,
              title: artifact.title,
              data: detail,
            });
          }
          return;
        }

        setPreviewState({
          status: "unsupported",
          artifactId: artifact.id,
          reason: `UNSUPPORTED_ARTIFACT_KIND:${artifact.artifactKind}`,
        });
      } catch (err) {
        if (scopeEpochRef.current !== myEpoch) return;
        if (err instanceof ApiClientError && (err.status === 401 || err.status === 403)) {
          setPreviewState({ status: "auth_denied", artifactId: artifact.id, code: err.code });
        } else {
          setPreviewState({
            status: "error",
            artifactId: artifact.id,
            code: err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err),
          });
        }
      }
    },
    [apiFetch, authenticated, revokePreviewUrl],
  );

  // Load tab data when open or tab/location/refresh changes
  useEffect(() => {
    if (!open || !authenticated) return;
    if (activeTab === "threads") {
      void loadThreads();
    } else if (activeTab === "notes") {
      void loadScopedNotes();
    } else if (activeTab === "artifacts") {
      void loadScopedArtifacts();
    }
  }, [open, activeTab, authenticated, locationKey, refreshSeq, loadThreads, loadScopedNotes, loadScopedArtifacts]);

  useEffect(() => {
    if (open && activeTab === "threads" && activeThreadId && authenticated) {
      void loadThreadMsgs(activeThreadId, { preserveOlder: true });
    } else {
      activeThreadIdRef.current = activeThreadId;
      threadFetchSeqRef.current += 1;
      threadStreamEpochRef.current += 1;
      threadStreamAbortRef.current?.abort();
      threadStreamAbortRef.current = null;
      seenThreadChunkIdsRef.current.clear();
      setStreamingThreadMessages([]);
    }
  }, [open, activeTab, activeThreadId, authenticated, refreshSeq, loadThreadMsgs]);

  // Auto-open selected artifact preview if requested from MessageFeed
  useEffect(() => {
    if (!open || activeTab !== "artifacts" || !selectedArtifactId || artifacts.length === 0) return;
    const target = artifacts.find((a) => a.id === selectedArtifactId);
    if (target) {
      void openArtifactPreview(target);
    }
  }, [open, activeTab, selectedArtifactId, artifacts, openArtifactPreview]);

  // Task FullTaskView + SSE stream with Last-Event-ID / after_offset / 410 snapshot fallback
  const loadTaskAndStream = useCallback(
    async (taskId: string) => {
      if (!authenticated) return;
      const myScopeEpoch = scopeEpochRef.current;
      const myTaskEpoch = taskEpochRef.current + 1;
      taskEpochRef.current = myTaskEpoch;
      taskAbortRef.current?.abort();
      const ctrl = new AbortController();
      taskAbortRef.current = ctrl;

      const isStale = () =>
        scopeEpochRef.current !== myScopeEpoch ||
        taskEpochRef.current !== myTaskEpoch ||
        ctrl.signal.aborted;

      setRunsLoading(true);
      setSseState("connecting");
      setSseEvents([]);
      setSseTruncated(0);

      try {
        const [task, sessionsRes, initialSse] = await Promise.all([
          fetchFullTask(apiFetch, taskId),
          apiFetch<{ items: BrowserSessionItem[] }>("/v1/browser/sessions").catch((err) => {
            if (!isStale()) {
              setBrowserUnavailableReason(
                err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : "BROWSER_BROKER_UNAVAILABLE",
              );
            }
            return { items: [] };
          }),
          fetch(`/v1/tasks/${encodeURIComponent(taskId)}/events/stream?limit=100`, {
            credentials: "include",
            signal: ctrl.signal,
          }).then((r) => (r.ok ? r.text() : "")),
        ]);
        if (isStale()) return;

        setTaskDetail(task);
        setBrowserSessions(sessionsRes.items ?? []);
        setRunsLoading(false);

        const seenOffsets = new Set<number>();
        const eventsAcc: TaskExecutionEventItem[] = [];
        const bufRef = { buf: "" };
        const initialRes = parseSseFrames(initialSse, bufRef, seenOffsets, eventsAcc, true);
        let lastOffset = initialRes.maxOffset;
        let truncatedTotal = initialRes.truncated;
        setSseEvents([...eventsAcc]);
        setSseTruncated(truncatedTotal);

        let currentState: string = task.state;
        if (TERMINAL_STATES.has(currentState)) {
          setSseState("closed");
          return;
        }

        setSseState("live");
        let consecutiveErrors = 0;

        while (!isStale() && !TERMINAL_STATES.has(currentState)) {
          try {
            const headers: Record<string, string> = {};
            if (lastOffset > 0) {
              headers["Last-Event-ID"] = String(lastOffset);
            }
            const resp = await fetch(
              `/v1/tasks/${encodeURIComponent(taskId)}/events/stream?after_offset=${lastOffset}&follow=true&max_polls=20`,
              { credentials: "include", headers, signal: ctrl.signal },
            );
            if (isStale()) break;

            if (resp.status === 410) {
              // 410 snapshot fallback via fetchFullTask + cursor reset
              setSseState("resyncing");
              lastOffset = 0;
              seenOffsets.clear();
              const snap = await fetchFullTask(apiFetch, taskId);
              if (isStale()) break;
              currentState = snap.state;
              setTaskDetail(snap);
              onTaskUpdatedRef.current?.();
              continue;
            }
            if (resp.status === 401 || resp.status === 404) {
              setSseState("error");
              break;
            }
            if (!resp.ok || !resp.body) {
              consecutiveErrors += 1;
              setSseState(consecutiveErrors >= 5 ? "error" : "reconnecting");
              if (consecutiveErrors >= 5) break;
              await new Promise((r) => setTimeout(r, Math.min(3000, 250 * 2 ** (consecutiveErrors - 1))));
              continue;
            }

            consecutiveErrors = 0;
            setSseState("live");
            const reader = resp.body.getReader();
            const decoder = new TextDecoder();
            while (true) {
              const { value, done } = await reader.read();
              if (done || isStale()) break;
              const chunk = decoder.decode(value, { stream: true });
              if (chunk) {
                const res = parseSseFrames(chunk, bufRef, seenOffsets, eventsAcc, false);
                if (res.maxOffset > lastOffset) lastOffset = res.maxOffset;
                truncatedTotal += res.truncated;
                if (res.added > 0) {
                  setSseEvents([...eventsAcc]);
                  setSseTruncated(truncatedTotal);
                }
              }
            }
            const tail = parseSseFrames(decoder.decode(), bufRef, seenOffsets, eventsAcc, true);
            if (tail.maxOffset > lastOffset) lastOffset = tail.maxOffset;
            truncatedTotal += tail.truncated;
            if (tail.added > 0 && !isStale()) {
              setSseEvents([...eventsAcc]);
              setSseTruncated(truncatedTotal);
            }
            const refreshed = await fetchFullTask(apiFetch, taskId);
            if (isStale()) break;
            currentState = refreshed.state;
            setTaskDetail(refreshed);
            onTaskUpdatedRef.current?.();
            if (!TERMINAL_STATES.has(currentState)) {
              await new Promise((r) => setTimeout(r, 200));
            }
          } catch (err) {
            if (isStale() || (err instanceof DOMException && err.name === "AbortError")) break;
            consecutiveErrors += 1;
            setSseState(consecutiveErrors >= 5 ? "error" : "reconnecting");
            if (consecutiveErrors >= 5) break;
            await new Promise((r) => setTimeout(r, Math.min(3000, 250 * 2 ** (consecutiveErrors - 1))));
          }
        }
        if (!isStale() && TERMINAL_STATES.has(currentState)) {
          setSseState("closed");
        }
      } catch (err) {
        if (!isStale()) {
          setRunsLoading(false);
          setSseState("error");
          setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
        }
      }
    },
    [apiFetch, authenticated],
  );

  useEffect(() => {
    if (!open || activeTab !== "runs" || !authenticated || !activeTaskId) {
      taskAbortRef.current?.abort();
      if (!activeTaskId) {
        setTaskDetail(null);
        setSseEvents([]);
        setSseState("idle");
      }
      return;
    }
    void loadTaskAndStream(activeTaskId);
    return () => {
      taskAbortRef.current?.abort();
    };
  }, [open, activeTab, authenticated, activeTaskId, refreshSeq, loadTaskAndStream]);

  const handleCreateThread = async () => {
    if (!location.channelId || !newThreadTitle.trim() || busy) return;
    setBusy(true);
    setPanelError(null);
    try {
      const th = await createThread(apiFetch, location.channelId, {
        title: newThreadTitle.trim(),
        originMessageId: pendingThreadOrigin?.id ?? null,
      });
      setNewThreadTitle("");
      onClearPendingThreadOrigin?.();
      setLocalThreadId(th.id);
      onSelectThreadId?.(th.id);
      await loadThreads();
      await loadThreadMsgs(th.id);
    } catch (err) {
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handlePostThreadReply = async () => {
    if (!activeThreadId || !threadReply.trim() || busy) return;
    setBusy(true);
    setPanelError(null);
    try {
      const res = await postThreadMessage(apiFetch, activeThreadId, {
        content: threadReply.trim(),
        model: selectedModel || null,
        dispatchTask: true,
      });
      setThreadReply("");
      if (res.taskDispatchError) {
        setPanelError(`タスク投入警告 (${res.taskDispatchError.code}): ${res.taskDispatchError.message}`);
      }
      const loaded = await loadThreadMsgs(activeThreadId, { preserveOlder: true });
      const alreadyFinalized = Boolean(
        res.message.runId &&
          loaded?.items.some((m) => m.role === "assistant" && m.runId === res.message.runId),
      );
      if (
        loaded &&
        loaded.activeRuns.length === 0 &&
        res.message.taskId &&
        res.message.runId &&
        !alreadyFinalized &&
        location.channelId
      ) {
        void startThreadStream(location.channelId, activeThreadId, res.message.taskId, [
          {
            runId: res.message.runId,
            taskId: res.message.taskId,
            replyToMessageId: res.message.id,
            status: "RUNNING",
            provisionalContent: "",
          },
        ]);
      }
      onTaskUpdated?.();
    } catch (err) {
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCreateNote = async () => {
    if (!noteAndArtifactScope || !noteTitle.trim() || !noteBody.trim() || busy) return;
    setBusy(true);
    setPanelError(null);
    try {
      await createNote(apiFetch, {
        scopeKind: noteAndArtifactScope.scopeKind,
        scopeId: noteAndArtifactScope.scopeId,
        sourceMessageId: pendingNoteSource?.id ?? null,
        title: noteTitle.trim(),
        body: noteBody.trim(),
        shareScope: noteShareScope,
      });
      setNoteTitle("");
      setNoteBody("");
      onClearPendingNoteSource?.();
      await loadScopedNotes();
    } catch (err) {
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteNote = async (noteId: string) => {
    if (busy) return;
    setBusy(true);
    setPanelError(null);
    try {
      await deleteNote(apiFetch, noteId);
      await loadScopedNotes();
    } catch (err) {
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDownloadGenerated = async (artifact: UiArtifactProjection) => {
    setPanelError(null);
    try {
      const res = await fetch(`/v1/artifacts/generated/${encodeURIComponent(artifact.id)}/download`, {
        credentials: "include",
      });
      if (res.status === 401 || res.status === 403) {
        setPanelError(`DOWNLOAD_DENIED (HTTP ${res.status})`);
        return;
      }
      if (!res.ok) {
        setPanelError(`DOWNLOAD_FAILED (HTTP ${res.status})`);
        return;
      }
      const blob = await res.blob();
      const url = registerObjectUrl(URL.createObjectURL(blob));
      const a = document.createElement("a");
      a.href = url;
      a.download = artifact.title || `artifact-${artifact.id.slice(0, 8)}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => revokeObjectUrl(url), 5000);
    } catch (err) {
      setPanelError(String(err));
    }
  };

  const handleRunControl = async (action: "pause" | "resume" | "cancel") => {
    if (!taskDetail || busy) return;
    setBusy(true);
    setPanelError(null);
    try {
      await controlTask(apiFetch, taskDetail.id, action);
      const updated = await fetchFullTask(apiFetch, taskDetail.id);
      setTaskDetail(updated);
      onTaskUpdated?.();
    } catch (err) {
      setPanelError(err instanceof ApiClientError ? `${err.code} (HTTP ${err.status})` : String(err));
    } finally {
      setBusy(false);
    }
  };

  const tabs: Array<{ id: RightPanelTab; label: string }> = [
    { id: "threads", label: "スレッド" },
    { id: "notes", label: "メモ" },
    { id: "artifacts", label: "成果物" },
    { id: "runs", label: "実行" },
  ];

  const mergedThreadMessages = useMemo(() => {
    const finalizedRuns = new Set(
      threadMessages.filter((m) => m.role === "assistant" && m.runId).map((m) => m.runId!),
    );
    const pending = streamingThreadMessages.filter((m) => !m.runId || !finalizedRuns.has(m.runId));
    return pending.length > 0 ? [...threadMessages, ...pending] : threadMessages;
  }, [threadMessages, streamingThreadMessages]);

  useLayoutEffect(() => {
    const el = threadFeedRef.current;
    const scopeChanged = threadPrevScopeRef.current !== activeThreadId;
    if (scopeChanged) {
      threadPrevScopeRef.current = activeThreadId;
      threadPrevLenRef.current = 0;
      threadNearBottomRef.current = true;
    }
    const firstId = mergedThreadMessages[0]?.id ?? null;
    const lastId = mergedThreadMessages[mergedThreadMessages.length - 1]?.id ?? null;
    if (!el) {
      threadPrevFirstIdRef.current = firstId;
      threadPrevLastIdRef.current = lastId;
      threadPrevLenRef.current = mergedThreadMessages.length;
      return;
    }
    const isPrepend =
      !scopeChanged &&
      threadPrevLenRef.current > 0 &&
      threadPrevFirstIdRef.current !== firstId &&
      threadPrevLastIdRef.current === lastId &&
      !threadNearBottomRef.current;

    if (mergedThreadMessages.length === 0) {
      threadNearBottomRef.current = true;
    } else if (scopeChanged || threadPrevLenRef.current === 0) {
      el.scrollTop = el.scrollHeight;
      threadNearBottomRef.current = true;
    } else if (isPrepend) {
      const delta = el.scrollHeight - threadPrevScrollHeightRef.current;
      if (delta > 0) {
        el.scrollTop += delta;
      }
    } else if (threadNearBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }
    threadPrevScrollHeightRef.current = el.scrollHeight;
    threadPrevFirstIdRef.current = firstId;
    threadPrevLastIdRef.current = lastId;
    threadPrevLenRef.current = mergedThreadMessages.length;
  }, [mergedThreadMessages, activeThreadId]);

  const handleThreadFeedScroll = () => {
    const el = threadFeedRef.current;
    if (!el) return;
    threadPrevScrollHeightRef.current = el.scrollHeight;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = distFromBottom <= 48;
    threadNearBottomRef.current = nearBottom;
    if (
      threadHasMoreOlder &&
      !threadLoadingOlder &&
      !nearBottom &&
      el.scrollHeight > el.clientHeight + 80 &&
      el.scrollTop <= 120
    ) {
      void loadOlderThreadMsgs();
    }
  };

  const taskBrowserSessions = useMemo(
    () => (activeTaskId ? browserSessions.filter((s) => s.taskId === activeTaskId) : []),
    [browserSessions, activeTaskId],
  );

  return (
    <aside
      id="v8-side"
      className={`v8-side ${open ? "open" : ""}`}
      aria-label="右サイドパネル"
      aria-hidden={!open}
      inert={!open ? true : undefined}
      data-testid="workspace-right-panel"
    >
      <div className="v8-side-top">
        <strong>ワークスペース詳細</strong>
        <button
          type="button"
          className="v8-icon-btn"
          aria-label="右パネルを閉じる"
          data-testid="right-panel-close-btn"
          onClick={onClose}
        >
          ✕
        </button>
      </div>

      <div className="v8-side-tabs" role="tablist" aria-label="右パネルタブ">
        {tabs.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            aria-selected={!showExtensionsTab && activeTab === t.id}
            className={`v8-side-tab ${!showExtensionsTab && activeTab === t.id ? "active" : ""}`}
            data-testid={`right-panel-tab-${t.id}`}
            onClick={() => {
              setShowExtensionsTab(false);
              onSelectTab(t.id);
            }}
          >
            {t.label}
          </button>
        ))}
        <button
          type="button"
          role="tab"
          aria-selected={showExtensionsTab}
          className={`v8-side-tab ${showExtensionsTab ? "active" : ""}`}
          data-testid="right-panel-tab-extensions"
          onClick={() => setShowExtensionsTab(true)}
        >
          拡張{evaluatedWidgets.length > 0 ? ` (${evaluatedWidgets.length})` : ""}
        </button>
      </div>

      <div className="v8-side-content">
        {panelError && (
          <div className="v8-panel-banner v8-panel-banner-danger" role="alert" data-testid="right-panel-error">
            {panelError}
          </div>
        )}

        {/* 1. Threads */}
        {!showExtensionsTab && activeTab === "threads" && (
          <div className="v8-side-list" data-testid="right-panel-threads">
            {!location.channelId ? (
              <div className="v8-side-card">
                <span className="v8-muted">チャットまたはチャンネルを選択するとスレッドを表示できます。</span>
              </div>
            ) : (
              <>
                <div className="v8-side-card">
                  <strong>新規スレッド作成</strong>
                  {pendingThreadOrigin && (
                    <div className="v8-muted">
                      元メッセージ: {pendingThreadOrigin.content.slice(0, 60)}
                      <button
                        type="button"
                        className="v8-link-btn"
                        onClick={() => onClearPendingThreadOrigin?.()}
                      >
                        解除
                      </button>
                    </div>
                  )}
                  <input
                    type="text"
                    className="v8-ir-input"
                    placeholder="スレッドタイトル..."
                    aria-label="スレッドタイトル"
                    data-testid="thread-create-input"
                    value={newThreadTitle}
                    onChange={(e) => setNewThreadTitle(e.target.value)}
                  />
                  <button
                    type="button"
                    className="v8-pill-btn on"
                    data-testid="thread-create-btn"
                    disabled={busy || !newThreadTitle.trim()}
                    onClick={() => void handleCreateThread()}
                  >
                    スレッド作成
                  </button>
                </div>

                {threadsLoading && <div className="v8-muted">スレッド読込中...</div>}
                {!threadsLoading && threads.length === 0 && (
                  <div className="v8-side-card" data-testid="threads-empty">
                    <span className="v8-muted">スレッドはまだありません。</span>
                  </div>
                )}

                {threads.map((th) => (
                  <button
                    key={th.id}
                    type="button"
                    className={`v8-side-card v8-thread-row ${activeThreadId === th.id ? "is-selected" : ""}`}
                    data-testid={`thread-item-${th.id}`}
                    onClick={() => {
                      setLocalThreadId(th.id);
                      onSelectThreadId?.(th.id);
                    }}
                  >
                    <div className="v8-side-card-head">
                      <strong>{th.title}</strong>
                      <span className="v8-muted">rev {th.revision}</span>
                    </div>
                  </button>
                ))}

                {activeThreadId && (
                  <div className="v8-side-card" data-testid="thread-detail-box">
                    <strong>スレッド内メッセージ ({mergedThreadMessages.length})</strong>
                    <div
                      ref={threadFeedRef}
                      className="v8-thread-messages"
                      data-testid="v8-thread-messages"
                      onScroll={handleThreadFeedScroll}
                    >
                      {threadHasMoreOlder && (
                        <button
                          type="button"
                          className="v8-pill-btn v8-load-older-btn"
                          data-testid="v8-thread-load-older-messages"
                          disabled={threadLoadingOlder}
                          onClick={() => void loadOlderThreadMsgs()}
                        >
                          {threadLoadingOlder ? "読み込み中..." : "過去のメッセージを読み込む"}
                        </button>
                      )}
                      {mergedThreadMessages.map((m) => (
                        <div key={m.id} className="v8-thread-msg" data-testid={`thread-msg-${m.id}`}>
                          <div className="v8-muted">
                            {m.role}
                            {m.deliveryStatus === "streaming" ? " (生成中...)" : m.deliveryStatus === "failed" ? " (失敗)" : ""} ·{" "}
                            {new Date(m.createdAt).toLocaleTimeString()}
                          </div>
                          <SafeMarkdown text={m.content || (m.deliveryStatus === "streaming" ? "思考中..." : "")} />
                        </div>
                      ))}
                    </div>
                    <textarea
                      rows={2}
                      className="v8-ir-input"
                      placeholder="スレッドに返信..."
                      aria-label="スレッド返信"
                      data-testid="thread-reply-input"
                      value={threadReply}
                      onChange={(e) => setThreadReply(e.target.value)}
                    />
                    <button
                      type="button"
                      className="v8-send-btn"
                      data-testid="thread-reply-send-btn"
                      disabled={busy || !threadReply.trim()}
                      onClick={() => void handlePostThreadReply()}
                    >
                      返信を送信
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        )}

        {/* 2. Notes */}
        {!showExtensionsTab && activeTab === "notes" && (
          <div className="v8-side-list" data-testid="right-panel-notes">
            {!noteAndArtifactScope ? (
              <div className="v8-side-card">
                <span className="v8-muted">チャットまたはチャンネルを選択するとメモを表示できます。</span>
              </div>
            ) : (
              <>
                <div className="v8-side-card">
                  <strong>メモを追加 ({noteAndArtifactScope.scopeKind})</strong>
                  {pendingNoteSource && (
                    <div className="v8-muted">
                      引用元メッセージ ID: {pendingNoteSource.id.slice(0, 8)}
                    </div>
                  )}
                  <input
                    type="text"
                    className="v8-ir-input"
                    placeholder="タイトル..."
                    aria-label="メモタイトル"
                    data-testid="note-title-input"
                    value={noteTitle}
                    onChange={(e) => setNoteTitle(e.target.value)}
                  />
                  <textarea
                    rows={3}
                    className="v8-ir-input"
                    placeholder="本文..."
                    aria-label="メモ本文"
                    data-testid="note-body-input"
                    value={noteBody}
                    onChange={(e) => setNoteBody(e.target.value)}
                  />
                  <label className="v8-ir-field">
                    <span className="v8-ir-field-label">共有範囲 (shareScope)</span>
                    <select
                      className="v8-ir-input"
                      aria-label="メモ共有範囲"
                      data-testid="note-share-scope-select"
                      value={noteShareScope}
                      onChange={(e) => setNoteShareScope(e.target.value as "private" | "space" | "channel")}
                    >
                      <option value="private">private</option>
                      <option value="channel">channel</option>
                      <option value="space">space</option>
                    </select>
                  </label>
                  <button
                    type="button"
                    className="v8-pill-btn on"
                    data-testid="note-create-btn"
                    disabled={busy || !noteTitle.trim() || !noteBody.trim()}
                    onClick={() => void handleCreateNote()}
                  >
                    メモ保存
                  </button>
                </div>

                {notesLoading && <div className="v8-muted">メモ読込中...</div>}
                {!notesLoading && notes.length === 0 && (
                  <div className="v8-side-card" data-testid="notes-empty">
                    <span className="v8-muted">メモはまだありません。</span>
                  </div>
                )}

                {notes.map((n) => (
                  <div key={n.id} className="v8-side-card" data-testid={`note-item-${n.id}`}>
                    <div className="v8-side-card-head">
                      <strong>{n.title}</strong>
                      <span className="v8-ir-badge v8-ir-badge-info" data-testid={`note-scope-${n.id}`}>
                        {n.shareScope}
                      </span>
                    </div>
                    <p className="v8-note-body">{n.body}</p>
                    <div className="v8-approval-btns">
                      <button
                        type="button"
                        className="v8-pill-btn v8-btn-danger"
                        data-testid={`note-delete-${n.id}`}
                        disabled={busy}
                        onClick={() => void handleDeleteNote(n.id)}
                      >
                        削除
                      </button>
                    </div>
                  </div>
                ))}
              </>
            )}
          </div>
        )}

        {/* 3. Artifacts */}
        {!showExtensionsTab && activeTab === "artifacts" && (
          <div className="v8-side-list" data-testid="right-panel-artifacts">
            {!noteAndArtifactScope ? (
              <div className="v8-side-card">
                <span className="v8-muted">チャットまたはチャンネルを選択すると成果物を表示できます。</span>
              </div>
            ) : (
              <>
                {artifactsLoading && (
                  <div className="v8-muted" data-testid="artifacts-loading">
                    成果物一覧を読み込み中...
                  </div>
                )}
                {!artifactsLoading && artifacts.length === 0 && (
                  <div className="v8-side-card" data-testid="artifacts-empty">
                    <span className="v8-muted">このスコープに紐づく成果物はありません。</span>
                  </div>
                )}

                {artifacts.map((art) => {
                  const artKind = String(art.artifactKind);
                  const displayKind = artKind === "mmi" ? "multimodal" : artKind;
                  return (
                  <div key={art.id} className="v8-side-card" data-testid={`artifact-item-${art.id}`}>
                    <div className="v8-side-card-head">
                      <strong>{art.title}</strong>
                      <span className="v8-ir-badge v8-ir-badge-info">
                        {displayKind} · {art.format}
                      </span>
                    </div>
                    <div className="v8-muted">
                      {art.mimeType} · {art.byteLength} bytes · status={art.status}
                    </div>
                    <div className="v8-approval-btns">
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`artifact-preview-btn-${art.id}`}
                        onClick={() => void openArtifactPreview(art)}
                      >
                        プレビュー
                      </button>
                      {artKind === "generated" && (
                        <button
                          type="button"
                          className="v8-pill-btn"
                          data-testid={`artifact-download-btn-${art.id}`}
                          onClick={() => void handleDownloadGenerated(art)}
                        >
                          ダウンロード
                        </button>
                      )}
                    </div>
                  </div>
                  );
                })}

                {previewState.status !== "idle" && (
                  <div className="v8-side-card" data-testid="artifact-preview-box">
                    {previewState.status === "loading" && (
                      <div className="v8-muted" data-testid="artifact-preview-loading">
                        プレビューを取得中...
                      </div>
                    )}
                    {previewState.status === "auth_denied" && (
                      <div className="v8-panel-banner v8-panel-banner-danger" data-testid="artifact-preview-denied">
                        権限拒否 ({previewState.code}): この成果物を閲覧する権限がありません。
                      </div>
                    )}
                    {previewState.status === "unsupported" && (
                      <div className="v8-panel-banner v8-panel-banner-warn" data-testid="artifact-preview-unsupported">
                        プレビュー未対応 ({previewState.reason})
                      </div>
                    )}
                    {previewState.status === "error" && (
                      <div className="v8-panel-banner v8-panel-banner-danger" data-testid="artifact-preview-error">
                        プレビュー取得失敗: {previewState.code}
                      </div>
                    )}
                    {previewState.status === "image" && (
                      <img
                        src={previewState.objectUrl}
                        alt={previewState.title}
                        className="v8-artifact-preview-img"
                        data-testid="artifact-preview-image"
                      />
                    )}
                    {previewState.status === "html_sandbox" && (
                      <iframe
                        title={`Sandbox preview: ${previewState.title}`}
                        sandbox=""
                        srcDoc={previewState.html}
                        className="v8-artifact-preview-iframe"
                        data-testid="artifact-preview-iframe"
                      />
                    )}
                    {previewState.status === "structured" && (
                      <pre className="v8-artifact-preview-json" data-testid="artifact-preview-json">
                        {JSON.stringify(previewState.data, null, 2)}
                      </pre>
                    )}
                    {previewState.status === "multimodal_chunks" && (
                      <div className="v8-side-list" data-testid="artifact-preview-chunks">
                        {previewState.chunks.map((c, idx) => (
                          <pre key={idx} className="v8-artifact-preview-json">
                            {c.text}
                          </pre>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        )}

        {/* 4. Runs & Execution */}
        {!showExtensionsTab && activeTab === "runs" && (
          <div className="v8-side-list" data-testid="right-panel-runs">
            {!activeTaskId ? (
              <div className="v8-side-card" data-testid="runs-empty">
                <span className="v8-muted">実行中のタスクまたはメッセージを選択すると実行詳細を表示します。</span>
              </div>
            ) : (
              <>
                {runsLoading && <div className="v8-muted">タスク詳細を取得中...</div>}

                {taskDetail && (() => {
                  const hasUnknownEffect = Boolean(
                    taskDetail.effects?.some((ef) => ef.status === "UNKNOWN" || ef.status === "SENDING"),
                  );
                  const needsReconcile =
                    taskDetail.state === "WAITING_RECONCILIATION" ||
                    taskDetail.run?.state === "WAITING_RECONCILIATION" ||
                    hasUnknownEffect;
                  const stateBadgeClass =
                    needsReconcile || taskDetail.state === "FAILED"
                      ? "v8-ir-badge-danger"
                      : taskDetail.state === "SUCCEEDED"
                        ? "v8-ir-badge-success"
                        : "v8-ir-badge-warning";
                  return (
                  <div className="v8-side-card" data-testid="runs-task-detail">
                    <div className="v8-side-card-head">
                      <strong>Task {taskDetail.id.slice(0, 8)}</strong>
                      <span
                        className={`v8-ir-badge ${stateBadgeClass}`}
                        data-testid="runs-task-state"
                      >
                        {needsReconcile && taskDetail.state === "SUCCEEDED"
                          ? "WAITING_RECONCILIATION"
                          : taskDetail.state}
                      </span>
                    </div>
                    {needsReconcile && (
                      <div className="v8-panel-banner v8-panel-banner-warn" data-testid="runs-reconcile-warning">
                        未確定効果 (UNKNOWN/SENDING) または要調停状態があります。自動再試行・成功扱いは行いません。
                      </div>
                    )}
                    {taskDetail.goalText && <p className="v8-note-body">{taskDetail.goalText}</p>}
                    <div className="v8-muted">
                      run={taskDetail.run.state ?? "none"} / SSE={sseState}
                    </div>
                    {taskDetail.run.result && (
                      <div data-testid="runs-task-result">
                        <SafeMarkdown text={taskDetail.run.result} />
                      </div>
                    )}

                    <div className="v8-approval-btns">
                      {!TERMINAL_STATES.has(taskDetail.state) && (
                        <>
                          {taskDetail.state === "PAUSED" ? (
                            <button
                              type="button"
                              className="v8-pill-btn"
                              data-testid="runs-resume-btn"
                              disabled={busy}
                              onClick={() => void handleRunControl("resume")}
                            >
                              再開
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="v8-pill-btn"
                              data-testid="runs-pause-btn"
                              disabled={busy}
                              onClick={() => void handleRunControl("pause")}
                            >
                              一時停止
                            </button>
                          )}
                          <button
                            type="button"
                            className="v8-pill-btn v8-btn-danger"
                            data-testid="runs-cancel-btn"
                            disabled={busy}
                            onClick={() => void handleRunControl("cancel")}
                          >
                            停止
                          </button>
                        </>
                      )}
                    </div>

                    {taskDetail.approvals.length > 0 && (
                      <div className="v8-side-list" data-testid="runs-approvals-list">
                        {taskDetail.approvals.map((apr) => (
                          <div key={apr.id} className="v8-approval-card">
                            <div className="v8-side-card-head">
                              <strong>{apr.tool}</strong>
                              <span className="v8-ir-badge v8-ir-badge-warning">{apr.decision}</span>
                            </div>
                            <div className="v8-muted">{apr.summary}</div>
                            {apr.decision === "PENDING" && (
                              <button
                                type="button"
                                className="v8-protected-control v8-protected-btn"
                                data-testid={`runs-open-approval-${apr.id}`}
                                onClick={() =>
                                  onOpenApproval({
                                    taskId: taskDetail.id,
                                    approval: apr,
                                    originTitle: taskDetail.goalText ?? undefined,
                                  })
                                }
                              >
                                承認ダイアログを開く
                              </button>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                  );
                })()}

                <div className="v8-side-card" data-testid="runs-sse-panel">
                  <div className="v8-side-card-head">
                    <strong>イベントストリーム (SSE)</strong>
                    <span className="v8-muted" data-testid="runs-sse-state">
                      {sseState}
                    </span>
                  </div>
                  {sseTruncated > 0 && (
                    <div className="v8-muted" data-testid="runs-sse-truncated">
                      古いイベント {sseTruncated} 件は DOM 保護のため省略しています。
                    </div>
                  )}
                  <div className="v8-sse-log" data-testid="runs-sse-log">
                    {sseEvents.length === 0 ? (
                      <span className="v8-muted">イベント待機中...</span>
                    ) : (
                      sseEvents.map((ev) => (
                        <div key={`${ev.offset}-${ev.id}`} className="v8-sse-row">
                          <code>#{ev.offset}</code> [{ev.kind}] {JSON.stringify(ev.payload)}
                        </div>
                      ))
                    )}
                  </div>
                </div>

                {/* Browser Live Observe vs Takeover */}
                <div className="v8-side-card" data-testid="runs-browser-entry">
                  <strong>Browser Live Observe / Takeover</strong>
                  {taskBrowserSessions.length > 0 ? (
                    <BrowserLiveObservationPanel
                      authenticated={authenticated}
                      taskId={activeTaskId}
                      sessions={taskBrowserSessions}
                      apiFetch={apiFetch}
                      onOpenTakeover={() => onOpenConsoleTool("browser")}
                    />
                  ) : (
                    <>
                      <p className="v8-muted" data-testid="runs-browser-disabled-reason">
                        {browserUnavailableReason
                          ? `Browser Broker 利用不可 (${browserUnavailableReason})`
                          : "このタスクに紐づく Browser セッションがありません（Observe / Takeover 無効）。"}
                      </p>
                      <div className="v8-approval-btns">
                        <button type="button" className="v8-pill-btn" disabled data-testid="runs-live-observe-disabled">
                          ライブ表示 (不可)
                        </button>
                        <button type="button" className="v8-pill-btn" disabled data-testid="runs-takeover-disabled">
                          操作引継 Takeover (不可)
                        </button>
                      </div>
                    </>
                  )}
                </div>
              </>
            )}
          </div>
        )}

        {/* 5. Active Studio Widgets (Tier 1 Declarative Extensions) */}
        {(showExtensionsTab || evaluatedWidgets.length > 0) && (
          <section
            className="v8-side-list"
            aria-label="有効なカスタムウィジェット"
            data-testid="v8-studio-widgets-panel"
            style={!showExtensionsTab ? { marginTop: 12 } : undefined}
          >
            <div className="v8-side-card-head">
              <strong>拡張ウィジェット ({evaluatedWidgets.length})</strong>
              {safeMode && (
                <span className="v8-ir-badge v8-ir-badge-warning">SAFE_MODE 停止中</span>
              )}
            </div>

            {evaluatedWidgets.length === 0 ? (
              <div className="v8-side-card" data-testid="v8-studio-widgets-empty">
                <span className="v8-muted">現在アクティブな Tier 1 ウィジェットはありません。</span>
              </div>
            ) : (
              evaluatedWidgets.map(({ release, evaluation }) => (
                <div
                  key={release.id}
                  className="v8-side-card"
                  data-testid={`v8-studio-widget-${release.id}`}
                >
                  <div className="v8-side-card-head">
                    <strong>{release.title}</strong>
                    <span className="v8-ir-badge v8-ir-badge-info">
                      {release.version} · epoch {revocationEpoch}
                    </span>
                  </div>
                  {evaluation.allowed ? (
                    <WidgetErrorBoundary
                      releaseId={release.id}
                      onCrash={(rid, reason) => {
                        if (!safeMode && !reportedQuarantinesRef.current.has(rid)) {
                          reportedQuarantinesRef.current.add(rid);
                          onQuarantineWidget?.(rid, reason);
                        }
                      }}
                    >
                      <SurfaceRenderer
                        rawSurface={release.artifact}
                        safeMode={safeMode}
                        onActionIntent={onActionIntent}
                        onValidationFailure={(info) => {
                          if (!safeMode && !reportedQuarantinesRef.current.has(release.id)) {
                            reportedQuarantinesRef.current.add(release.id);
                            onQuarantineWidget?.(release.id, `${info.code}: ${info.message}`);
                          }
                        }}
                        testId={`v8-studio-widget-surface-${release.id}`}
                      />
                    </WidgetErrorBoundary>
                  ) : (
                    <div
                      className="v8-panel-banner v8-panel-banner-warn"
                      role="alert"
                      data-testid={`v8-studio-widget-blocked-${release.id}`}
                    >
                      ウィジェットは安全なフォールバック状態です (
                      {evaluation.reason ?? (safeMode ? "SAFE_MODE_ACTIVE" : "BLOCKED")})
                    </div>
                  )}
                </div>
              ))
            )}
          </section>
        )}
      </div>
    </aside>
  );
}
