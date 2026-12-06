import { KeyboardEvent, lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  createClientRequest,
  makeIdempotencyKey,
  revokeAllObjectUrls,
  type ApprovalRow,
  type BrowserObservation,
  type BrowserSessionItem,
  type CampaignItem,
  type CapabilityItem,
  type ConnectorOAuthStartResult,
  type ConnectorProviderItem,
  type ConnectorProvidersResponse,
  type ConnectorTestResult,
  type ConsentItem,
  type ContextPolicyItem,
  type DevCycleItem,
  type DevDebugFindingItem,
  type DevDesignDecisionItem,
  type DevPrRecordItem,
  type DevProjectItem,
  type DeviceCapabilitiesItem,
  type DeviceConsentItem,
  type DeviceDetailResponse,
  type DeviceDispatchItem,
  type DeviceItem,
  type DryRunPreview,
  type EventDispatchReceiptItem,
  type EventIngressReceiptItem,
  type EventQueueStats,
  type EventSubscriptionItem,
  type EventWorkerHealth,
  type FullTaskView,
  type IntelligenceAnalysisResult,
  type IntelligenceEntityMapping,
  type IntelligenceRadarResult,
  type IntelligenceReliabilityProfile,
  type IntelligenceStatus,
  type MemoryItem,
  type MemoryRevisionItem,
  type ModelCatalogItem,
  type ModelCatalogResponse,
  type NotificationBinding,
  type NotificationIntentItem,
  type ResourceProjection,
  type SemanticMemoryStatus,
  type SessionInfo,
  type TaskListResponse,
  type TaskSummary,
  type WatchChangeDetail,
  type WatchChangePreviewResponse,
  type WatchItem,
} from "./api/client";
import AuthSessionBar from "./components/AuthSessionBar";
import CapabilitiesBanner from "./components/CapabilitiesBanner";
import ConfirmDialog, { type ConfirmRequest } from "./components/ConfirmDialog";
import TaskWorkspace, {
  type SseConnectionState,
  type TaskSubmitOutcome,
  type TaskTimelineItem,
} from "./components/TaskWorkspace";

const ArtifactGeneratorPanel = lazy(() => import("./components/ArtifactGeneratorPanel"));
const AutomationAndNotifyPanel = lazy(() => import("./components/AutomationAndNotifyPanel"));
const BrowserTakeoverPanel = lazy(() => import("./components/BrowserTakeoverPanel"));
const ChangeIntelligencePanel = lazy(() => import("./components/ChangeIntelligencePanel"));
const ConnectorPanel = lazy(() => import("./components/ConnectorPanel"));
const DevelopmentPanel = lazy(() => import("./components/DevelopmentPanel"));
const DeviceControlPanel = lazy(() => import("./components/DeviceControlPanel"));
const EventSubscriptionsPanel = lazy(() => import("./components/EventSubscriptionsPanel"));
const ExtractionPreviewPanel = lazy(() => import("./components/ExtractionPreviewPanel"));
const IntelligencePanel = lazy(() => import("./components/IntelligencePanel"));
const MemoryAndPolicyPanel = lazy(() => import("./components/MemoryAndPolicyPanel"));

export type SubTab =
  | "tasks"
  | "memory"
  | "browser"
  | "automation"
  | "device"
  | "extraction"
  | "artifacts"
  | "connectors"
  | "intelligence"
  | "events"
  | "development";

const SUB_TABS: Array<[SubTab, string]> = [
  ["tasks", "Tasks・承認"],
  ["memory", "Memory・Policy"],
  ["browser", "Browser Takeover"],
  ["automation", "Automation・通知"],
  ["device", "Device・実機制御"],
  ["extraction", "Web抽出"],
  ["artifacts", "生成ドキュメント・資料"],
  ["connectors", "Connectors"],
  ["intelligence", "Intelligence・分析"],
  ["events", "Event・Webhook"],
  ["development", "Development・自律開発"],
];

const VALID_SUB_TABS = new Set<string>(SUB_TABS.map(([id]) => id));
const TERMINAL_TASK_STATES = new Set([
  "SUCCEEDED",
  "FAILED",
  "CANCELLED",
  "EXPIRED",
  "BUDGET_EXHAUSTED",
]);
const MAX_SSE_EVENTS = 200;
const MAX_SEEN_OFFSETS = 1000;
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
]);

function sanitizePayloadObject(val: unknown, depth = 0): unknown {
  if (depth > 4) return "[nested]";
  if (val === null || typeof val !== "object") return val;
  if (Array.isArray(val)) return val.slice(0, 20).map((item) => sanitizePayloadObject(item, depth + 1));
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(val as Record<string, unknown>)) {
    if (REDACTED_KEYS.has(k.toLowerCase())) continue;
    out[k] = sanitizePayloadObject(v, depth + 1);
  }
  return out;
}

function consumeSseFrames(
  chunk: string,
  state: { buf: string; lastOffset: number; truncatedCount: number },
  seenOffsets: Set<number>,
  linesOut: string[],
  timelineOut: TaskTimelineItem[],
  flushTrailing = false,
): number {
  state.buf += chunk;
  const parts = state.buf.split(/\r?\n\r?\n/);
  if (flushTrailing) {
    state.buf = "";
  } else {
    state.buf = parts.pop() ?? "";
  }
  let added = 0;
  for (const frame of parts) {
    const trimmed = frame.trim();
    if (!trimmed) continue;
    let idStr = "";
    let eventKind = "";
    const dataLines: string[] = [];
    for (const ln of trimmed.split(/\r?\n/)) {
      if (ln.startsWith(":")) continue; // heartbeat comment never advances cursor
      if (ln.startsWith("id:")) {
        idStr = ln.slice(3).trim();
      } else if (ln.startsWith("event:")) {
        eventKind = ln.slice(6).trim();
      } else if (ln.startsWith("data:")) {
        dataLines.push(ln.slice(5).trim());
      }
    }
    const rawData = dataLines.join("\n");
    if (!rawData && !eventKind) continue;
    let offset = Number(idStr);
    let displayLine = trimmed;
    let timelineItem: TaskTimelineItem = {
      offset: Number.isFinite(offset) ? offset : 0,
      kind: eventKind || "event",
      occurredAt: null,
      summary: rawData.slice(0, 240),
    };
    if (rawData) {
      try {
        const parsed = JSON.parse(rawData) as {
          offset?: number;
          kind?: string;
          occurredAt?: string;
          payload?: Record<string, unknown>;
        };
        if (typeof parsed.offset === "number" && Number.isFinite(parsed.offset)) {
          offset = parsed.offset;
        }
        const kindLabel = parsed.kind || eventKind || "event";
        const tsLabel = parsed.occurredAt ? ` (${parsed.occurredAt})` : "";
        const safePayload = sanitizePayloadObject(parsed.payload ?? parsed) as Record<string, unknown>;
        const summaryStr = JSON.stringify(safePayload);
        displayLine = `#${Number.isFinite(offset) ? offset : "?"} [${kindLabel}]${tsLabel} ${summaryStr}`;
        timelineItem = {
          offset: Number.isFinite(offset) ? offset : 0,
          kind: kindLabel,
          occurredAt: parsed.occurredAt ?? null,
          summary: summaryStr.slice(0, 260),
          tool: typeof safePayload?.tool === "string" ? safePayload.tool : null,
          status: typeof safePayload?.status === "string" ? safePayload.status : null,
          evidenceUrl:
            typeof safePayload?.sourceUrl === "string"
              ? safePayload.sourceUrl
              : typeof safePayload?.url === "string"
                ? safePayload.url
                : null,
          observedAt: typeof safePayload?.observedAt === "string" ? safePayload.observedAt : null,
          verified: typeof safePayload?.verified === "boolean" ? safePayload.verified : null,
          artifactId: typeof safePayload?.artifactId === "string" ? safePayload.artifactId : null,
        };
      } catch {
        displayLine = eventKind ? `[${eventKind}] ${rawData}` : rawData;
      }
    }
    if (Number.isFinite(offset) && offset > 0) {
      if (seenOffsets.has(offset)) continue;
      seenOffsets.add(offset);
      if (seenOffsets.size > MAX_SEEN_OFFSETS) {
        const first = seenOffsets.values().next().value;
        if (first !== undefined) seenOffsets.delete(first);
      }
      state.lastOffset = Math.max(state.lastOffset, offset);
    }
    linesOut.push(displayLine);
    timelineOut.push(timelineItem);
    if (linesOut.length > MAX_SSE_EVENTS) {
      const overflow = linesOut.length - MAX_SSE_EVENTS;
      linesOut.splice(0, overflow);
      timelineOut.splice(0, overflow);
      state.truncatedCount += overflow;
    }
    added += 1;
  }
  return added;
}

function readInitialUrlParams(): { sub: SubTab | null; taskId: string | null } {
  if (typeof window === "undefined") return { sub: null, taskId: null };
  try {
    const params = new URLSearchParams(window.location.search);
    const subRaw = params.get("sub");
    const taskRaw = params.get("task");
    const sub = subRaw && VALID_SUB_TABS.has(subRaw) ? (subRaw as SubTab) : null;
    const taskId = taskRaw && /^[0-9a-f-]{8,64}$/i.test(taskRaw.trim()) ? taskRaw.trim() : null;
    return { sub, taskId };
  } catch {
    return { sub: null, taskId: null };
  }
}

function syncUrlParams(sub: SubTab, taskId: string | null, authenticated: boolean): void {
  if (typeof window === "undefined") return;
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("sub", sub);
    if (authenticated && taskId) {
      url.searchParams.set("task", taskId);
    } else {
      url.searchParams.delete("task");
    }
    window.history.replaceState(null, "", url.toString());
  } catch {
    // ignore history restrictions
  }
}

type ConsoleProps = {
  requestedSubTab?: { tab: SubTab; seq: number } | null;
  sharedSession?: SessionInfo | null;
  sharedAuthBusy?: boolean;
  onSharedSessionChange?: (info: SessionInfo | null, csrf: string | null) => void;
};

export default function ConsoleView({
  requestedSubTab,
  sharedSession,
  sharedAuthBusy = false,
  onSharedSessionChange,
}: ConsoleProps = {}) {
  const initialUrl = useMemo(() => readInitialUrlParams(), []);
  const [subTab, setSubTab] = useState<SubTab>(requestedSubTab?.tab ?? initialUrl.sub ?? "tasks");
  const [localSession, setLocalSession] = useState<SessionInfo | null>(null);
  const session = sharedSession !== undefined ? sharedSession : localSession;
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [confirmReq, setConfirmReq] = useState<ConfirmRequest | null>(null);

  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [taskTotal, setTaskTotal] = useState<number | undefined>(undefined);
  const [taskHasMore, setTaskHasMore] = useState(false);
  const [taskQuery, setTaskQuery] = useState<{ q: string; state: string; offset: number }>({
    q: "",
    state: "",
    offset: 0,
  });
  const [models, setModels] = useState<ModelCatalogItem[]>([]);
  const [modelsGatewayConnected, setModelsGatewayConnected] = useState(false);
  const [resourceStatus, setResourceStatus] = useState<ResourceProjection | null>(null);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [taskDetail, setTaskDetail] = useState<FullTaskView | null>(null);
  const [eventsText, setEventsText] = useState("");
  const [timelineEvents, setTimelineEvents] = useState<TaskTimelineItem[]>([]);
  const [streamPreviewText, setStreamPreviewText] = useState("");
  const [sseStatus, setSseStatus] = useState<SseConnectionState>("IDLE");
  const [ssePaused, setSsePaused] = useState(false);
  const [sseTruncatedCount, setSseTruncatedCount] = useState(0);

  const [sessions, setSessions] = useState<BrowserSessionItem[]>([]);
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [observation, setObservation] = useState<BrowserObservation | null>(null);
  const [takeoverResult, setTakeoverResult] = useState<{
    authStatus?: string;
    authenticated?: boolean;
    observation?: string;
  } | null>(null);

  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [revisionsByMemory, setRevisionsByMemory] = useState<Record<string, MemoryRevisionItem[]>>({});
  const [consents, setConsents] = useState<ConsentItem[]>([]);
  const [contextPolicy, setContextPolicy] = useState<ContextPolicyItem | null>(null);
  const [semanticStatus, setSemanticStatus] = useState<SemanticMemoryStatus | null>(null);

  const [campaigns, setCampaigns] = useState<CampaignItem[]>([]);
  const [selectedCampaignId, setSelectedCampaignId] = useState<string | null>(null);
  const [campaignEventsText, setCampaignEventsText] = useState("");
  const [watches, setWatches] = useState<WatchItem[]>([]);
  const [bindings, setBindings] = useState<NotificationBinding[]>([]);
  const [notifications, setNotifications] = useState<NotificationIntentItem[]>([]);
  const [watchPreview, setWatchPreview] = useState<DryRunPreview | null>(null);
  const [manualPreview, setManualPreview] = useState<DryRunPreview | null>(null);
  const [changeDetail, setChangeDetail] = useState<WatchChangeDetail | null>(null);
  const [changePreview, setChangePreview] = useState<WatchChangePreviewResponse | null>(null);
  const [changeDisabledReason, setChangeDisabledReason] = useState<string | null>(null);
  const [capabilities, setCapabilities] = useState<CapabilityItem[]>([]);
  const [devProjects, setDevProjects] = useState<DevProjectItem[]>([]);
  const [selectedDevProjectId, setSelectedDevProjectId] = useState<string | null>(null);
  const [devCycles, setDevCycles] = useState<DevCycleItem[]>([]);
  const [selectedDevCycleId, setSelectedDevCycleId] = useState<string | null>(null);
  const [devDesigns, setDevDesigns] = useState<DevDesignDecisionItem[]>([]);
  const [devDebugFindings, setDevDebugFindings] = useState<DevDebugFindingItem[]>([]);
  const [devPrRecords, setDevPrRecords] = useState<DevPrRecordItem[]>([]);
  const [deviceCapabilities, setDeviceCapabilities] = useState<DeviceCapabilitiesItem | null>(null);
  const [devices, setDevices] = useState<DeviceItem[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string | null>(null);
  const [selectedDevice, setSelectedDevice] = useState<DeviceItem | null>(null);
  const [deviceConsents, setDeviceConsents] = useState<DeviceConsentItem[]>([]);
  const [deviceDispatches, setDeviceDispatches] = useState<DeviceDispatchItem[]>([]);
  const [deviceUnknownCount, setDeviceUnknownCount] = useState(0);
  const [connectorsEnabled, setConnectorsEnabled] = useState(false);
  const [connectorsDisabledReason, setConnectorsDisabledReason] = useState<string | null>(null);
  const [connectorsVaultConfigured, setConnectorsVaultConfigured] = useState(true);
  const [connectorsVaultDisabledReason, setConnectorsVaultDisabledReason] = useState<string | null>(null);
  const [connectorsOAuthEnabled, setConnectorsOAuthEnabled] = useState(false);
  const [connectorsOAuthDisabledReason, setConnectorsOAuthDisabledReason] = useState<string | null>(null);
  const [connectorProviders, setConnectorProviders] = useState<ConnectorProviderItem[]>([]);
  const [connectorOAuthStarts, setConnectorOAuthStarts] = useState<
    Record<string, ConnectorOAuthStartResult>
  >({});
  const [connectorTestResults, setConnectorTestResults] = useState<
    Record<string, ConnectorTestResult>
  >({});
  const [intelStatus, setIntelStatus] = useState<IntelligenceStatus | null>(null);
  const [intelAnalysis, setIntelAnalysis] = useState<IntelligenceAnalysisResult | null>(null);
  const [intelMappings, setIntelMappings] = useState<IntelligenceEntityMapping[]>([]);
  const [intelProfiles, setIntelProfiles] = useState<IntelligenceReliabilityProfile[]>([]);
  const [intelRadar, setIntelRadar] = useState<IntelligenceRadarResult | null>(null);
  const [eventsEnabled, setEventsEnabled] = useState(false);
  const [eventsDisabledReason, setEventsDisabledReason] = useState<string | null>(null);
  const [eventDispatchMode, setEventDispatchMode] = useState<string>("manual_dispatch_only");
  const [eventWorkerHealth, setEventWorkerHealth] = useState<EventWorkerHealth | null>(null);
  const [eventStats, setEventStats] = useState<EventQueueStats | null>(null);
  const [eventSubs, setEventSubs] = useState<EventSubscriptionItem[]>([]);
  const [selectedEventSubId, setSelectedEventSubId] = useState<string | null>(null);
  const [selectedEventSubStats, setSelectedEventSubStats] = useState<EventQueueStats | null>(null);
  const [eventIngressReceipts, setEventIngressReceipts] = useState<EventIngressReceiptItem[]>([]);
  const [eventDispatchReceipts, setEventDispatchReceipts] = useState<EventDispatchReceiptItem[]>([]);
  const [lastIssuedEventSecret, setLastIssuedEventSecret] = useState<string | null>(null);
  const [lastEventDryRun, setLastEventDryRun] = useState<string | null>(null);

  const csrfRef = useRef<string | null>(sharedSession?.csrfToken ?? null);
  const sessionRef = useRef<SessionInfo | null>(session);
  sessionRef.current = session;
  if (sharedSession?.csrfToken) {
    csrfRef.current = sharedSession.csrfToken;
  }

  const subTabRef = useRef<SubTab>(subTab);
  subTabRef.current = subTab;
  const taskQueryRef = useRef(taskQuery);
  taskQueryRef.current = taskQuery;
  const ssePausedRef = useRef(ssePaused);
  ssePausedRef.current = ssePaused;
  const loadedSlicesRef = useRef<Set<SubTab>>(new Set());

  const authEpochRef = useRef(0);
  const workspaceEpochRef = useRef(0);
  const taskEpochRef = useRef(0);
  const browserEpochRef = useRef(0);
  const campaignEpochRef = useRef(0);
  const devEpochRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const sliceAbortRef = useRef<AbortController | null>(null);
  const taskAbortRef = useRef<AbortController | null>(null);
  const browserAbortRef = useRef<AbortController | null>(null);
  const campaignAbortRef = useRef<AbortController | null>(null);
  const devAbortRef = useRef<AbortController | null>(null);
  const consoleBodyRef = useRef<HTMLDivElement | null>(null);
  const confirmSeqRef = useRef(0);
  const tabRefs = useRef<Record<SubTab, HTMLButtonElement | null>>({
    tasks: null,
    memory: null,
    browser: null,
    automation: null,
    extraction: null,
    connectors: null,
    events: null,
    development: null,
    device: null,
    artifacts: null,
    intelligence: null,
  });

  const applySession = useCallback(
    (next: SessionInfo | null, csrf: string | null) => {
      csrfRef.current = csrf;
      setLocalSession(next);
      onSharedSessionChange?.(next, csrf);
    },
    [onSharedSessionChange],
  );

  const clearAllState = useCallback(() => {
    authEpochRef.current += 1;
    workspaceEpochRef.current += 1;
    taskEpochRef.current += 1;
    browserEpochRef.current += 1;
    campaignEpochRef.current += 1;
    devEpochRef.current += 1;
    abortRef.current?.abort();
    sliceAbortRef.current?.abort();
    taskAbortRef.current?.abort();
    browserAbortRef.current?.abort();
    campaignAbortRef.current?.abort();
    devAbortRef.current?.abort();
    loadedSlicesRef.current.clear();
    revokeAllObjectUrls();
    applySession(null, null);
    setConfirmReq(null);
    setTasks([]);
    setTaskTotal(undefined);
    setTaskHasMore(false);
    setTaskQuery({ q: "", state: "", offset: 0 });
    setModels([]);
    setModelsGatewayConnected(false);
    setResourceStatus(null);
    setSelectedTaskId(null);
    setTaskDetail(null);
    setEventsText("");
    setTimelineEvents([]);
    setStreamPreviewText("");
    setSseStatus("IDLE");
    setSsePaused(false);
    setSseTruncatedCount(0);
    setSessions([]);
    setSelectedSessionId(null);
    setObservation(null);
    setTakeoverResult(null);
    setMemories([]);
    setRevisionsByMemory({});
    setConsents([]);
    setContextPolicy(null);
    setSemanticStatus(null);
    setCampaigns([]);
    setSelectedCampaignId(null);
    setCampaignEventsText("");
    setWatches([]);
    setBindings([]);
    setNotifications([]);
    setWatchPreview(null);
    setManualPreview(null);
    setChangeDetail(null);
    setChangePreview(null);
    setChangeDisabledReason(null);
    setCapabilities([]);
    setDevProjects([]);
    setSelectedDevProjectId(null);
    setDevCycles([]);
    setSelectedDevCycleId(null);
    setDevDesigns([]);
    setDevDebugFindings([]);
    setDevPrRecords([]);
    setDeviceCapabilities(null);
    setDevices([]);
    setSelectedDeviceId(null);
    setSelectedDevice(null);
    setDeviceConsents([]);
    setDeviceDispatches([]);
    setDeviceUnknownCount(0);
    setConnectorsEnabled(false);
    setConnectorsDisabledReason(null);
    setConnectorsVaultConfigured(true);
    setConnectorsVaultDisabledReason(null);
    setConnectorsOAuthEnabled(false);
    setConnectorsOAuthDisabledReason(null);
    setConnectorProviders([]);
    setConnectorOAuthStarts({});
    setConnectorTestResults({});
    setIntelStatus(null);
    setIntelAnalysis(null);
    setIntelMappings([]);
    setIntelProfiles([]);
    setIntelRadar(null);
    setEventsEnabled(false);
    setEventsDisabledReason(null);
    setEventDispatchMode("manual_dispatch_only");
    setEventWorkerHealth(null);
    setEventStats(null);
    setEventSubs([]);
    setSelectedEventSubId(null);
    setSelectedEventSubStats(null);
    setEventIngressReceipts([]);
    setEventDispatchReceipts([]);
    setLastIssuedEventSecret(null);
    setLastEventDryRun(null);
    syncUrlParams(subTabRef.current, null, false);
  }, [applySession]);

  const apiFetch = useMemo(
    () => createClientRequest(() => csrfRef.current, clearAllState),
    [clearAllState],
  );

  const loadTaskMetadata = useCallback(
    async (taskId: string, signal?: AbortSignal) => {
      const [detail, memRes, polRes, streamRes] = await Promise.all([
        apiFetch<FullTaskView>(`/v1/tasks/${taskId}`, { signal }),
        apiFetch<{ items: MemoryItem[] }>(`/v1/tasks/${taskId}/memory`, { signal }).catch(() => ({ items: [] })),
        apiFetch<{ policy: ContextPolicyItem | null }>(`/v1/tasks/${taskId}/context-policy`, { signal }).catch(() => ({
          policy: null,
        })),
        apiFetch<{ deltas?: string[] }>(`/v1/tasks/${taskId}/stream`, { signal }).catch(() => ({ deltas: [] })),
      ]);
      const streamText = Array.isArray(streamRes.deltas) ? streamRes.deltas.join("") : "";
      return { detail, memories: memRes.items, policy: polRes.policy, streamText };
    },
    [apiFetch],
  );

  const loadSubTabSlice = useCallback(
    async (targetTab: SubTab, force = false) => {
      if (!sessionRef.current?.authenticated) return;
      if (!force && loadedSlicesRef.current.has(targetTab)) return;
      const myAuthEpoch = authEpochRef.current;
      const myWorkspaceEpoch = workspaceEpochRef.current;
      sliceAbortRef.current?.abort();
      const ctrl = new AbortController();
      sliceAbortRef.current = ctrl;
      const isStale = () =>
        authEpochRef.current !== myAuthEpoch ||
        workspaceEpochRef.current !== myWorkspaceEpoch ||
        ctrl.signal.aborted;

      try {
        if (targetTab === "memory") {
          const [conRes, semRes] = await Promise.allSettled([
            apiFetch<{ items: ConsentItem[] }>("/v1/memory/consents", { signal: ctrl.signal }),
            apiFetch<SemanticMemoryStatus>("/v1/memory/semantic/status", { signal: ctrl.signal }),
          ]);
          if (isStale()) return;
          if (conRes.status === "fulfilled") setConsents(conRes.value.items);
          if (semRes.status === "fulfilled") setSemanticStatus(semRes.value);
          loadedSlicesRef.current.add("memory");
        } else if (targetTab === "browser") {
          const bRes = await apiFetch<{ items: BrowserSessionItem[] }>("/v1/browser/sessions", { signal: ctrl.signal });
          if (isStale()) return;
          setSessions(bRes.items);
          loadedSlicesRef.current.add("browser");
        } else if (targetTab === "automation") {
          const [cRes, wRes, bindRes, notRes] = await Promise.allSettled([
            apiFetch<{ items: CampaignItem[] }>("/v1/campaigns", { signal: ctrl.signal }),
            apiFetch<{ items: WatchItem[] }>("/v1/watches", { signal: ctrl.signal }),
            apiFetch<{ items: NotificationBinding[] }>("/v1/notifications/bindings", { signal: ctrl.signal }),
            apiFetch<{ items: NotificationIntentItem[] }>("/v1/notifications", { signal: ctrl.signal }),
          ]);
          if (isStale()) return;
          if (cRes.status === "fulfilled") setCampaigns(cRes.value.items);
          if (wRes.status === "fulfilled") setWatches(wRes.value.items);
          if (bindRes.status === "fulfilled") setBindings(bindRes.value.items);
          if (notRes.status === "fulfilled") setNotifications(notRes.value.items);
          loadedSlicesRef.current.add("automation");
        } else if (targetTab === "connectors") {
          const connRes = await apiFetch<ConnectorProvidersResponse>("/v1/connectors/providers", {
            signal: ctrl.signal,
          });
          if (isStale()) return;
          setConnectorsEnabled(Boolean(connRes.enabled));
          setConnectorsDisabledReason(connRes.reason ?? null);
          setConnectorsVaultConfigured(connRes.vaultConfigured ?? true);
          setConnectorsVaultDisabledReason(connRes.vaultDisabledReason ?? null);
          setConnectorsOAuthEnabled(Boolean(connRes.oauthEnabled));
          setConnectorsOAuthDisabledReason(connRes.oauthDisabledReason ?? null);
          setConnectorProviders(Array.isArray(connRes.providers) ? connRes.providers : []);
          loadedSlicesRef.current.add("connectors");
        } else if (targetTab === "events") {
          const evSubRes = await apiFetch<{
            enabled: boolean;
            reason?: string;
            dispatchMode?: string;
            workerHealth?: EventWorkerHealth;
            stats?: EventQueueStats;
            subscriptions: EventSubscriptionItem[];
          }>("/v1/events/subscriptions", { signal: ctrl.signal });
          if (isStale()) return;
          setEventsEnabled(Boolean(evSubRes.enabled));
          setEventsDisabledReason(evSubRes.reason ?? null);
          setEventDispatchMode(evSubRes.dispatchMode ?? "manual_dispatch_only");
          setEventWorkerHealth(evSubRes.workerHealth ?? null);
          setEventStats(evSubRes.stats ?? null);
          setEventSubs(Array.isArray(evSubRes.subscriptions) ? evSubRes.subscriptions : []);
          loadedSlicesRef.current.add("events");
        } else if (targetTab === "development") {
          const [devProjRes, devCycRes] = await Promise.allSettled([
            apiFetch<{ items: DevProjectItem[] }>("/v1/development/projects", { signal: ctrl.signal }),
            apiFetch<{ items: DevCycleItem[] }>("/v1/development/cycles", { signal: ctrl.signal }),
          ]);
          if (isStale()) return;
          if (devProjRes.status === "fulfilled") setDevProjects(devProjRes.value.items);
          if (devCycRes.status === "fulfilled") setDevCycles(devCycRes.value.items);
          loadedSlicesRef.current.add("development");
        }
      } catch (err) {
        if (isStale()) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
      }
    },
    [apiFetch],
  );

  const buildTasksPath = useCallback((q: string, state: string, offset: number) => {
    const params = new URLSearchParams();
    params.set("limit", "25");
    if (offset > 0) params.set("offset", String(offset));
    if (q.trim()) params.set("q", q.trim());
    if (state.trim()) params.set("state", state.trim());
    return `/v1/tasks?${params.toString()}`;
  }, []);

  const refreshWorkspace = useCallback(async () => {
    const myAuthEpoch = authEpochRef.current;
    const myWorkspaceEpoch = workspaceEpochRef.current + 1;
    workspaceEpochRef.current = myWorkspaceEpoch;
    loadedSlicesRef.current.clear();
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const isStale = () =>
      authEpochRef.current !== myAuthEpoch ||
      workspaceEpochRef.current !== myWorkspaceEpoch ||
      ctrl.signal.aborted;

    const qState = taskQueryRef.current;
    const settled = await Promise.allSettled([
      apiFetch<TaskListResponse>(buildTasksPath(qState.q, qState.state, qState.offset), { signal: ctrl.signal }),
      apiFetch<{ items: BrowserSessionItem[] }>("/v1/browser/sessions", { signal: ctrl.signal }),
      apiFetch<{ capabilities: CapabilityItem[] }>("/v1/step4/capabilities", { signal: ctrl.signal }),
      apiFetch<ModelCatalogResponse>("/v1/models", { signal: ctrl.signal }),
      apiFetch<ResourceProjection>("/v1/resources", { signal: ctrl.signal }),
    ]);
    if (isStale()) return;

    const [tRes, bRes, capRes, modRes, resRes] = settled;
    if (tRes.status === "fulfilled") {
      setTasks(tRes.value.items);
      setTaskTotal(tRes.value.total);
      setTaskHasMore(Boolean(tRes.value.hasMore));
    }
    if (bRes.status === "fulfilled") setSessions(bRes.value.items);
    if (capRes.status === "fulfilled") setCapabilities(capRes.value.capabilities);
    if (modRes.status === "fulfilled") {
      setModels(Array.isArray(modRes.value.models) ? modRes.value.models : []);
      setModelsGatewayConnected(Boolean(modRes.value.gatewayConnected));
    }
    if (resRes.status === "fulfilled") {
      setResourceStatus(resRes.value);
    }

    loadedSlicesRef.current.add("tasks");
    loadedSlicesRef.current.add("browser");
    if (subTabRef.current !== "tasks" && subTabRef.current !== "browser") {
      await loadSubTabSlice(subTabRef.current, true);
    }
    if (isStale()) return;

    const partialFailures = settled
      .filter((r): r is PromiseRejectedResult => r.status === "rejected")
      .map((r) => (r.reason instanceof ApiClientError ? `${r.reason.status} (${r.reason.code})` : String(r.reason)));
    if (partialFailures.length > 0) {
      setErrorMsg(`一部データ取得に失敗: ${partialFailures.join(", ")}`);
    }
  }, [apiFetch, buildTasksPath, loadSubTabSlice]);

  const loadDeviceDetail = useCallback(
    async (deviceId: string) => {
      const detail = await apiFetch<DeviceDetailResponse>(
        `/v1/devices/${encodeURIComponent(deviceId)}`,
      );
      setSelectedDeviceId(detail.device.deviceId);
      setSelectedDevice(detail.device);
      setDeviceConsents(detail.consents);
      setDeviceDispatches(detail.dispatches);
      setDeviceUnknownCount(detail.unknownCount);
    },
    [apiFetch],
  );

  const refreshDevices = useCallback(async () => {
    const capRes = await apiFetch<DeviceCapabilitiesItem>("/v1/devices/capabilities");
    setDeviceCapabilities(capRes);
    if (capRes.managementAvailable === false) {
      setDevices([]);
      return;
    }
    const devRes = await apiFetch<{ devices: DeviceItem[] }>("/v1/devices");
    setDevices(devRes.devices);
    if (selectedDeviceId) {
      await loadDeviceDetail(selectedDeviceId);
    }
  }, [apiFetch, loadDeviceDetail, selectedDeviceId]);

  const loadTaskDetail = useCallback(
    async (taskId: string) => {
      const myAuthEpoch = authEpochRef.current;
      const myTaskEpoch = taskEpochRef.current + 1;
      taskEpochRef.current = myTaskEpoch;
      taskAbortRef.current?.abort();
      const ctrl = new AbortController();
      taskAbortRef.current = ctrl;
      const isStale = () =>
        authEpochRef.current !== myAuthEpoch || taskEpochRef.current !== myTaskEpoch || ctrl.signal.aborted;

      try {
        const [{ detail, memories: mems, policy, streamText }, initialSse] = await Promise.all([
          loadTaskMetadata(taskId, ctrl.signal),
          fetch(`/v1/tasks/${encodeURIComponent(taskId)}/events/stream?limit=100`, {
            credentials: "include",
            signal: ctrl.signal,
          }).then((r) => {
            if (r.status === 401) {
              clearAllState();
              return "";
            }
            return r.ok ? r.text() : "";
          }),
        ]);
        if (isStale()) return;

        const seenOffsets = new Set<number>();
        const formattedLines: string[] = [];
        const timeline: TaskTimelineItem[] = [];
        const sseState = { buf: "", lastOffset: 0, truncatedCount: 0 };
        consumeSseFrames(initialSse, sseState, seenOffsets, formattedLines, timeline, true);

        setTaskDetail(detail);
        setMemories(mems);
        setContextPolicy(policy);
        setStreamPreviewText(streamText);
        setEventsText(formattedLines.join("\n"));
        setTimelineEvents([...timeline]);
        setSseTruncatedCount(sseState.truncatedCount);
        setSsePaused(false);
        ssePausedRef.current = false;

        let currentState: string = detail.state;
        if (TERMINAL_TASK_STATES.has(currentState)) {
          setSseStatus("ENDED");
          return;
        }

        setSseStatus("LIVE");
        void (async () => {
          let debounceTimer: ReturnType<typeof setTimeout> | null = null;
          const refreshLive = async () => {
            if (isStale()) return;
            try {
              const qState = taskQueryRef.current;
              const [meta, listRes] = await Promise.all([
                loadTaskMetadata(taskId, ctrl.signal),
                apiFetch<TaskListResponse>(buildTasksPath(qState.q, qState.state, qState.offset), {
                  signal: ctrl.signal,
                }).catch(() => null),
              ]);
              if (isStale()) return;
              currentState = meta.detail.state;
              setTaskDetail(meta.detail);
              setMemories(meta.memories);
              setContextPolicy(meta.policy);
              setStreamPreviewText(meta.streamText);
              if (listRes) {
                setTasks(listRes.items);
                setTaskTotal(listRes.total);
                setTaskHasMore(Boolean(listRes.hasMore));
              }
            } catch {
              // Ignore transient poll errors unless persistent
            }
          };
          const scheduleRefresh = () => {
            if (debounceTimer) return;
            debounceTimer = setTimeout(() => {
              debounceTimer = null;
              void refreshLive();
            }, 200);
          };
          try {
            let consecutiveFailures = 0;
            while (!isStale() && !TERMINAL_TASK_STATES.has(currentState)) {
              if (ssePausedRef.current) {
                setSseStatus("PAUSED");
                await new Promise((resolve) => setTimeout(resolve, 350));
                continue;
              }
              try {
                const headers: Record<string, string> = {};
                if (sseState.lastOffset > 0) {
                  headers["Last-Event-ID"] = String(sseState.lastOffset);
                }
                const streamResp = await fetch(
                  `/v1/tasks/${encodeURIComponent(taskId)}/events/stream?after_offset=${sseState.lastOffset}&follow=true&max_polls=20`,
                  { credentials: "include", headers, signal: ctrl.signal },
                );
                if (isStale()) break;
                if (streamResp.status === 401) {
                  clearAllState();
                  break;
                }
                if (streamResp.status === 404) {
                  setSseStatus("DISCONNECTED");
                  break;
                }
                if (streamResp.status === 410) {
                  // Cursor expired / retention gap: reset cursor & re-sync snapshot
                  sseState.lastOffset = 0;
                  seenOffsets.clear();
                  await refreshLive();
                  continue;
                }
                if (!streamResp.ok || !streamResp.body) {
                  consecutiveFailures += 1;
                  setSseStatus(consecutiveFailures >= 5 ? "DISCONNECTED" : "RECONNECTING");
                  if (consecutiveFailures >= 5) break;
                  const delayMs = Math.min(5000, 300 * 2 ** (consecutiveFailures - 1) + Math.floor(Math.random() * 150));
                  await new Promise((resolve) => setTimeout(resolve, delayMs));
                  continue;
                }
                consecutiveFailures = 0;
                setSseStatus("LIVE");
                const reader = streamResp.body.getReader();
                const decoder = new TextDecoder();
                while (true) {
                  if (ssePausedRef.current || isStale()) {
                    await reader.cancel().catch(() => undefined);
                    break;
                  }
                  const { value, done } = await reader.read();
                  if (done || isStale()) break;
                  const chunk = decoder.decode(value, { stream: true });
                  if (chunk) {
                    const added = consumeSseFrames(chunk, sseState, seenOffsets, formattedLines, timeline);
                    if (added > 0) {
                      setEventsText(formattedLines.join("\n"));
                      setTimelineEvents([...timeline]);
                      setSseTruncatedCount(sseState.truncatedCount);
                      scheduleRefresh();
                    }
                  }
                }
                const tailAdded = consumeSseFrames(decoder.decode(), sseState, seenOffsets, formattedLines, timeline, true);
                if (tailAdded > 0 && !isStale()) {
                  setEventsText(formattedLines.join("\n"));
                  setTimelineEvents([...timeline]);
                  setSseTruncatedCount(sseState.truncatedCount);
                }
                if (debounceTimer) {
                  clearTimeout(debounceTimer);
                  debounceTimer = null;
                }
                await refreshLive();
                if (!isStale() && !TERMINAL_TASK_STATES.has(currentState)) {
                  await new Promise((resolve) => setTimeout(resolve, 250));
                }
              } catch (streamErr) {
                if (isStale() || (streamErr instanceof DOMException && streamErr.name === "AbortError")) break;
                consecutiveFailures += 1;
                setSseStatus(consecutiveFailures >= 5 ? "DISCONNECTED" : "RECONNECTING");
                if (consecutiveFailures >= 5) break;
                const delayMs = Math.min(5000, 300 * 2 ** (consecutiveFailures - 1) + Math.floor(Math.random() * 150));
                await new Promise((resolve) => setTimeout(resolve, delayMs));
              }
            }
            if (!isStale() && TERMINAL_TASK_STATES.has(currentState)) {
              setSseStatus("ENDED");
            }
          } finally {
            if (debounceTimer) clearTimeout(debounceTimer);
          }
        })();
      } catch (err) {
        if (isStale()) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setSseStatus("DISCONNECTED");
        setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : "タスク詳細の取得に失敗しました");
      }
    },
    [apiFetch, buildTasksPath, clearAllState, loadTaskMetadata],
  );

  useEffect(() => {
    if (requestedSubTab) {
      setSubTab(requestedSubTab.tab);
    }
  }, [requestedSubTab]);

  useEffect(() => {
    syncUrlParams(subTab, selectedTaskId, Boolean(session?.authenticated));
  }, [subTab, selectedTaskId, session?.authenticated]);

  useEffect(() => {
    if (session?.authenticated) {
      void loadSubTabSlice(subTab);
      if (subTab === "device") {
        void refreshDevices().catch(() => undefined);
      }
    }
  }, [subTab, session?.authenticated, loadSubTabSlice, refreshDevices]);

  // Restore HttpOnly cookie session transparently across page reloads (no protected fetches before auth!)
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const info = await apiFetch<SessionInfo>("/v1/auth/session");
        if (!active || !info.authenticated) return;
        const prev = sessionRef.current;
        if (
          prev &&
          prev.authenticated &&
          (prev.tenantId !== info.tenantId || prev.userId !== info.userId || prev.workspaceId !== info.workspaceId)
        ) {
          clearAllState();
        }
        applySession(info, info.csrfToken ?? null);
        await refreshWorkspace();
        if (active && initialUrl.taskId) {
          setSelectedTaskId(initialUrl.taskId);
          void loadTaskDetail(initialUrl.taskId);
        }
      } catch {
        // 401 when unauthenticated on initial load is expected
      }
    })();
    return () => {
      active = false;
      abortRef.current?.abort();
      sliceAbortRef.current?.abort();
      taskAbortRef.current?.abort();
      browserAbortRef.current?.abort();
      campaignAbortRef.current?.abort();
      devAbortRef.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Reconnect disconnected SSE when browser tab becomes visible again
  useEffect(() => {
    function onVis() {
      if (
        document.visibilityState === "visible" &&
        sessionRef.current?.authenticated &&
        selectedTaskId &&
        sseStatus === "DISCONNECTED" &&
        !ssePausedRef.current
      ) {
        void loadTaskDetail(selectedTaskId);
      }
    }
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, [loadTaskDetail, selectedTaskId, sseStatus]);

  useEffect(() => {
    const el = consoleBodyRef.current;
    if (!el) return;
    if (confirmReq) {
      el.setAttribute("inert", "");
    } else {
      el.removeAttribute("inert");
    }
  }, [confirmReq]);

  const loadCampaignEvents = useCallback(async (cid: string) => {
    const myAuthEpoch = authEpochRef.current;
    const myCampaignEpoch = campaignEpochRef.current + 1;
    campaignEpochRef.current = myCampaignEpoch;
    campaignAbortRef.current?.abort();
    const ctrl = new AbortController();
    campaignAbortRef.current = ctrl;
    const isStale = () =>
      authEpochRef.current !== myAuthEpoch ||
      campaignEpochRef.current !== myCampaignEpoch ||
      ctrl.signal.aborted;

    setSelectedCampaignId(cid);
    setCampaignEventsText("");
    try {
      const evRes = await fetch(`/v1/campaigns/${encodeURIComponent(cid)}/events/stream`, {
        credentials: "include",
        signal: ctrl.signal,
      });
      if (isStale()) return;
      const text = evRes.ok ? await evRes.text() : "";
      if (isStale()) return;
      setCampaignEventsText(text);
    } catch {
      if (!isStale()) setCampaignEventsText("");
    }
  }, []);

  function selectTask(taskId: string) {
    setSelectedTaskId(taskId);
    setTaskDetail(null);
    setEventsText("");
    setTimelineEvents([]);
    setStreamPreviewText("");
    setSseStatus("IDLE");
    setSsePaused(false);
    setSseTruncatedCount(0);
    setMemories([]);
    setRevisionsByMemory({});
    setContextPolicy(null);
    void loadTaskDetail(taskId);
  }

  async function runAction(label: string, fn: () => Promise<void>): Promise<boolean> {
    setBusy(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      await fn();
      setStatusMsg(label);
      return true;
    } catch (err) {
      setStatusMsg(null);
      setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
      return false;
    } finally {
      setBusy(false);
    }
  }

  function askConfirmation(
    spec: Omit<ConfirmRequest, "onConfirm" | "requestId">,
    onConfirmedAction: () => Promise<boolean>,
  ): Promise<boolean> {
    return new Promise((resolve) => {
      let settled = false;
      confirmSeqRef.current += 1;
      setConfirmReq({
        ...spec,
        requestId: `confirm-${confirmSeqRef.current}`,
        cancelLabel: spec.cancelLabel ?? "キャンセル",
        onConfirm: async () => {
          if (settled) return;
          settled = true;
          setConfirmReq(null);
          const ok = await onConfirmedAction();
          resolve(ok);
        },
      });
      confirmResolveRef.current = () => {
        if (settled) return;
        settled = true;
        setConfirmReq(null);
        resolve(false);
      };
    });
  }

  const confirmResolveRef = useRef<() => void>(() => setConfirmReq(null));
  const handleConfirmClose = useCallback(() => confirmResolveRef.current(), []);

  async function handleLogin(token: string): Promise<boolean> {
    return runAction("Cookie セッションを開始しました。", async () => {
      const info = await apiFetch<SessionInfo>("/v1/auth/session", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      const prev = sessionRef.current;
      if (
        prev &&
        prev.authenticated &&
        (prev.tenantId !== info.tenantId || prev.userId !== info.userId || prev.workspaceId !== info.workspaceId)
      ) {
        clearAllState();
      }
      applySession(info, info.csrfToken ?? null);
      await refreshWorkspace();
    });
  }

  async function handleLogout() {
    setBusy(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      await apiFetch("/v1/auth/session", { method: "DELETE" });
      clearAllState();
      setStatusMsg("ログアウトしました。");
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 401) {
        clearAllState();
        setStatusMsg("セッションは既に失効していました。ログアウトしました。");
      } else {
        setErrorMsg(
          `サーバー側のセッション失効に失敗しました（状態は維持されています）: ${
            err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err)
          }`,
        );
      }
    } finally {
      setBusy(false);
    }
  }

  function handleTabKeyDown(e: KeyboardEvent<HTMLButtonElement>, idx: number) {
    let nextIdx = idx;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % SUB_TABS.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + SUB_TABS.length) % SUB_TABS.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = SUB_TABS.length - 1;
    else return;
    e.preventDefault();
    const [nextTab] = SUB_TABS[nextIdx];
    setSubTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  }

  const selectBrowserSession = useCallback(
    async (sid: string): Promise<boolean> => {
      const myAuthEpoch = authEpochRef.current;
      const myBrowserEpoch = browserEpochRef.current + 1;
      browserEpochRef.current = myBrowserEpoch;
      browserAbortRef.current?.abort();
      const ctrl = new AbortController();
      browserAbortRef.current = ctrl;
      const isBrowserStale = () =>
        authEpochRef.current !== myAuthEpoch ||
        browserEpochRef.current !== myBrowserEpoch ||
        ctrl.signal.aborted;

      setSelectedSessionId(sid);
      setObservation(null);
      setTakeoverResult(null);
      setBusy(true);
      setErrorMsg(null);
      setStatusMsg(null);
      try {
        const obs = await apiFetch<BrowserObservation>(`/v1/browser/sessions/${sid}/observation`, {
          signal: ctrl.signal,
        });
        if (isBrowserStale()) return false;
        setObservation(obs);
        setStatusMsg("Browser 観測を取得しました。");
        return true;
      } catch (err) {
        if (isBrowserStale()) return false;
        if (err instanceof DOMException && err.name === "AbortError") return false;
        setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
        return false;
      } finally {
        if (browserEpochRef.current === myBrowserEpoch) {
          setBusy(false);
        }
      }
    },
    [apiFetch],
  );

  async function handleSearchTasks(q: string, state: string, offset: number) {
    const nextQ = { q, state, offset };
    setTaskQuery(nextQ);
    taskQueryRef.current = nextQ;
    if (!sessionRef.current?.authenticated) return;
    setBusy(true);
    setErrorMsg(null);
    try {
      const res = await apiFetch<TaskListResponse>(buildTasksPath(q, state, offset));
      setTasks(res.items);
      setTaskTotal(res.total);
      setTaskHasMore(Boolean(res.hasMore));
    } catch (err) {
      setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateTaskWithOptions(opts: {
    goal: string;
    profile: "default" | "browser" | "sandbox" | "anthropic";
    model?: string | null;
    deadlineAt?: string | null;
    idempotencyKey: string;
  }): Promise<TaskSubmitOutcome> {
    setBusy(true);
    setErrorMsg(null);
    setStatusMsg(null);
    try {
      const payload: Record<string, unknown> = {
        schemaVersion: "1.0",
        goal: opts.goal,
        profile: opts.profile,
      };
      if (opts.model) payload.model = opts.model;
      if (opts.deadlineAt) payload.deadlineAt = opts.deadlineAt;
      const res = await apiFetch<{ taskId: string }>("/v1/tasks", {
        method: "POST",
        headers: { "Idempotency-Key": opts.idempotencyKey },
        body: JSON.stringify(payload),
      });
      await refreshWorkspace();
      selectTask(res.taskId);
      setStatusMsg("タスクを投入しました。");
      return { ok: true, taskId: res.taskId };
    } catch (err) {
      if (err instanceof ApiClientError) {
        setErrorMsg(`${err.status} (${err.code})`);
        const retryable = err.status === 429 || err.status === 503 || err.status === 502 || err.status === 504;
        return {
          ok: false,
          retryable,
          unknownAck: err.status === 502 || err.status === 504,
          retryAfterSeconds: err.retryAfterSeconds,
          code: err.code,
          status: err.status,
        };
      }
      const msg = err instanceof Error ? err.message : String(err);
      setErrorMsg(msg);
      return {
        ok: false,
        retryable: true,
        unknownAck: true,
        code: "NETWORK_AMBIGUOUS",
      };
    } finally {
      setBusy(false);
    }
  }

  const detailMatchesSelected = Boolean(selectedTaskId && taskDetail && taskDetail.id === selectedTaskId);

  return (
    <section className="console" aria-label="Agent Console">
      <div className="console" ref={consoleBodyRef}>
        <AuthSessionBar
          session={session}
          busy={busy || sharedAuthBusy}
          onLogin={handleLogin}
          onLogout={handleLogout}
          onRefresh={() => runAction("最新状態を取得しました。", refreshWorkspace)}
        />

        {statusMsg && (
          <div className="banner" role="status" aria-live="polite" data-testid="console-status-banner">
            {statusMsg}
          </div>
        )}
        {errorMsg && (
          <div className="banner banner-error" role="alert" data-testid="console-error-banner">
            {errorMsg}
          </div>
        )}

        <div className="subtabs" role="tablist" aria-label="Console パネル切替">
          {SUB_TABS.map(([id, text], idx) => (
            <button
              key={id}
              ref={(el) => {
                tabRefs.current[id] = el;
              }}
              id={`tab-${id}`}
              type="button"
              role="tab"
              aria-selected={subTab === id}
              aria-controls={`tabpanel-${id}`}
              tabIndex={subTab === id ? 0 : -1}
              className={subTab === id ? "subtab subtab-active" : "subtab"}
              onClick={() => {
                setSubTab(id);
                if (id === "device" && sessionRef.current?.authenticated) {
                  void refreshDevices().catch(() => undefined);
                }
              }}
              onKeyDown={(e) => handleTabKeyDown(e, idx)}
              data-testid={`tab-${id}`}
            >
              {text}
            </button>
          ))}
        </div>

        <div role="tabpanel" id={`tabpanel-${subTab}`} aria-labelledby={`tab-${subTab}`} tabIndex={0}>
          {subTab === "tasks" && (
            <TaskWorkspace
              authenticated={Boolean(session?.authenticated)}
              busy={busy}
              tasks={tasks}
              taskTotal={taskTotal}
              taskHasMore={taskHasMore}
              taskSearch={taskQuery.q}
              taskStateFilter={taskQuery.state}
              taskPageOffset={taskQuery.offset}
              models={models}
              modelsGatewayConnected={modelsGatewayConnected}
              resourceStatus={resourceStatus}
              selectedTaskId={selectedTaskId}
              taskDetail={taskDetail}
              detailMatchesSelected={detailMatchesSelected}
              eventsText={eventsText}
              timelineEvents={timelineEvents}
              streamPreviewText={streamPreviewText}
              sseStatus={sseStatus}
              ssePaused={ssePaused}
              sseTruncatedCount={sseTruncatedCount}
              browserSessions={sessions}
              apiFetch={apiFetch}
              onOpenTakeover={(sid) => {
                setSubTab("browser");
                void selectBrowserSession(sid);
              }}
              onCreateTask={(goal, profile, model) =>
                runAction("タスクを投入しました。", async () => {
                  const payload: Record<string, unknown> = { schemaVersion: "1.0", goal, profile };
                  if (model) payload.model = model;
                  const res = await apiFetch<{ taskId: string }>("/v1/tasks", {
                    method: "POST",
                    body: JSON.stringify(payload),
                  });
                  await refreshWorkspace();
                  selectTask(res.taskId);
                })
              }
              onCreateTaskWithOptions={handleCreateTaskWithOptions}
              onSearchTasks={(q, state, offset) => void handleSearchTasks(q, state, offset)}
              onSelectTask={selectTask}
              onToggleSsePause={() => setSsePaused((p) => !p)}
              onReconnectSse={() => {
                if (selectedTaskId) void loadTaskDetail(selectedTaskId);
              }}
              onRefreshTask={() => {
                if (selectedTaskId) void loadTaskDetail(selectedTaskId);
              }}
              onControlTask={(action) => {
                if (!selectedTaskId) return Promise.resolve(false);
                const exec = () =>
                  runAction(`Task ${action} を実行しました。`, async () => {
                    await apiFetch(`/v1/tasks/${selectedTaskId}/${action}`, { method: "POST" });
                    await refreshWorkspace();
                    await loadTaskDetail(selectedTaskId);
                  });
                if (action === "cancel") {
                  return askConfirmation(
                    {
                      title: "Task キャンセルの確認",
                      summary: `Task ${selectedTaskId.slice(0, 8)} をキャンセルします。実行中処理の再開はできません。`,
                      confirmLabel: "キャンセルを実行",
                      danger: true,
                    },
                    exec,
                  );
                }
                return exec();
              }}
              onSteerTask={(newGoal) =>
                runAction("Steer を送信しました。", async () => {
                  if (!taskDetail) return;
                  await apiFetch(`/v1/tasks/${taskDetail.id}/steer`, {
                    method: "POST",
                    body: JSON.stringify({
                      schemaVersion: "1.0",
                      goal: newGoal,
                      expectedGoalRevision: taskDetail.goalRevision,
                    }),
                  });
                  await refreshWorkspace();
                  await loadTaskDetail(taskDetail.id);
                })
              }
              onDecideApproval={(approval: ApprovalRow, decision: "APPROVED" | "REJECTED") =>
                askConfirmation(
                  {
                    title: decision === "APPROVED" ? "外部作用・実行承認 (APPROVE)" : "承認リクエスト拒否 (REJECT)",
                    summary:
                      decision === "APPROVED"
                        ? "以下の外部作用または高権限ツール実行を承認します。"
                        : "以下のリクエストを拒否します。",
                    details: [
                      { label: "ツール", value: approval.tool },
                      { label: "リスク種別", value: approval.riskClass ?? "未指定" },
                      { label: "内容要約", value: approval.summary },
                      { label: "SHA-256", value: approval.requestSha256 },
                      { label: "Goal / Ver", value: `rev=${approval.goalRevision} / ver=${approval.recordVersion}` },
                      ...(approval.expiresAt
                        ? [{ label: "有効期限", value: new Date(approval.expiresAt).toLocaleString() }]
                        : []),
                    ],
                    warning:
                      decision === "APPROVED"
                        ? "承認後の外部送信・決済・確定操作は原則として自動取り消しができません。"
                        : undefined,
                    confirmLabel: decision === "APPROVED" ? "承認を確定" : "拒否を確定",
                    danger: decision === "REJECTED",
                  },
                  () =>
                    runAction(`承認 ${decision} を記録しました。`, async () => {
                      try {
                        await apiFetch(`/v1/approvals/${approval.id}/decision`, {
                          method: "POST",
                          body: JSON.stringify({
                            schemaVersion: "1.0",
                            decision,
                            requestSha256: approval.requestSha256,
                            expectedRecordVersion: approval.recordVersion,
                          }),
                        });
                      } finally {
                        if (selectedTaskId) await loadTaskDetail(selectedTaskId);
                      }
                    }),
                )
              }
            />
          )}

          {subTab !== "tasks" && (
            <Suspense
              fallback={
                <div className="panel">
                  <p className="muted">パネルを読み込み中です...</p>
                </div>
              }
            >
              {subTab === "memory" && (
                <MemoryAndPolicyPanel
                  authenticated={Boolean(session?.authenticated)}
                  busy={busy}
                  selectedTaskId={selectedTaskId}
                  memories={memories}
                  revisionsByMemory={revisionsByMemory}
                  consents={consents}
                  contextPolicy={contextPolicy}
                  semanticStatus={semanticStatus}
                  onRefreshSemanticStatus={() =>
                    runAction("Semantic Memory 状態を取得しました。", async () => {
                      const query = selectedTaskId ? `?taskId=${encodeURIComponent(selectedTaskId)}` : "";
                      const st = await apiFetch<SemanticMemoryStatus>(`/v1/memory/semantic/status${query}`);
                      setSemanticStatus(st);
                    })
                  }
                  onRequestSemanticReindex={() =>
                    runAction("Semantic Reindex をキューに追加しました。", async () => {
                      await apiFetch("/v1/memory/semantic/reindex", {
                        method: "POST",
                        body: JSON.stringify(selectedTaskId ? { taskId: selectedTaskId } : {}),
                      });
                      const query = selectedTaskId ? `?taskId=${encodeURIComponent(selectedTaskId)}` : "";
                      const st = await apiFetch<SemanticMemoryStatus>(`/v1/memory/semantic/status${query}`);
                      setSemanticStatus(st);
                    })
                  }
                  onRevokeMemory={(memoryId) =>
                    askConfirmation(
                      {
                        title: "Memory 削除（復元時再適用防止）",
                        summary: "選択した記憶項目を削除し、バックアップ復元時も再適用されないよう削除履歴を記録します。",
                        details: [{ label: "Memory ID", value: memoryId }],
                        warning: "削除履歴の記録後は同じ内容を復元しても利用できなくなります。",
                        confirmLabel: "削除を確定",
                        danger: true,
                      },
                      () =>
                        runAction("記憶を削除し復元時再適用を防止しました。", async () => {
                          if (!selectedTaskId) return;
                          await apiFetch(`/v1/tasks/${selectedTaskId}/memory/${memoryId}`, { method: "DELETE" });
                          await loadTaskDetail(selectedTaskId);
                          await loadSubTabSlice("memory", true);
                        }),
                    )
                  }
                  onCreateMemory={(payload) =>
                    runAction("Memory を暗号化保存しました。", async () => {
                      if (!selectedTaskId) return;
                      const srcRes = await apiFetch<{ artifactId: string }>(
                        `/v1/tasks/${selectedTaskId}/memory/source`,
                        {
                          method: "POST",
                          headers: { "Content-Type": "text/plain; charset=utf-8" },
                          body: payload.text,
                        },
                      );
                      const nowIso = new Date().toISOString();
                      const expIso = new Date(Date.now() + payload.retentionDays * 86400 * 1000).toISOString();
                      await apiFetch(`/v1/tasks/${selectedTaskId}/memory`, {
                        method: "POST",
                        headers: { "Idempotency-Key": makeIdempotencyKey("mem") },
                        body: JSON.stringify({
                          schemaVersion: "1.0",
                          sourceArtifactRef: srcRes.artifactId,
                          projectionArtifactRef: srcRes.artifactId,
                          recipient: payload.recipient,
                          consentBasis: payload.consentBasis,
                          observedAt: nowIso,
                          expiresAt: expIso,
                        }),
                      });
                      await loadTaskDetail(selectedTaskId);
                      await loadSubTabSlice("memory", true);
                    })
                  }
                  onUpdateMemory={(memoryId, payload) =>
                    runAction("Memory メタデータを更新しました。", async () => {
                      if (!selectedTaskId) return;
                      await apiFetch(`/v1/tasks/${selectedTaskId}/memory/${memoryId}`, {
                        method: "PATCH",
                        body: JSON.stringify({
                          schemaVersion: "1.0",
                          expectedRevision: String(payload.expectedRevision),
                          ...(payload.recipient !== undefined ? { recipient: payload.recipient } : {}),
                          ...(payload.expiresAt !== undefined ? { expiresAt: payload.expiresAt } : {}),
                        }),
                      });
                      await loadTaskDetail(selectedTaskId);
                      await loadSubTabSlice("memory", true);
                    })
                  }
                  onLoadRevisions={(memoryId) =>
                    runAction("記憶履歴を取得しました。", async () => {
                      if (!selectedTaskId) return;
                      const res = await apiFetch<{ items: MemoryRevisionItem[] }>(
                        `/v1/tasks/${selectedTaskId}/memory/${memoryId}/revisions`,
                      );
                      setRevisionsByMemory((prev) => ({ ...prev, [memoryId]: res.items }));
                    })
                  }
                  onGrantConsent={(recipient) =>
                    runAction(`${recipient} への Memory 送信同意を付与しました。`, async () => {
                      await apiFetch(`/v1/memory/consents/${encodeURIComponent(recipient)}`, { method: "POST" });
                      await refreshWorkspace();
                      await loadSubTabSlice("memory", true);
                    })
                  }
                  onRevokeConsent={(recipient) =>
                    runAction(`${recipient} への Memory 送信同意を撤回しました。`, async () => {
                      await apiFetch(`/v1/memory/consents/${encodeURIComponent(recipient)}`, { method: "DELETE" });
                      await refreshWorkspace();
                      await loadSubTabSlice("memory", true);
                    })
                  }
                  onSaveContextPolicy={(payload) =>
                    runAction("Context Policy を更新しました。", async () => {
                      if (!selectedTaskId) return;
                      await apiFetch(`/v1/tasks/${selectedTaskId}/context-policy`, {
                        method: "PUT",
                        body: JSON.stringify({ schemaVersion: "1.0", ...payload }),
                      });
                      await loadTaskDetail(selectedTaskId);
                    })
                  }
                />
              )}

              {subTab === "browser" && (
                <BrowserTakeoverPanel
                  authenticated={Boolean(session?.authenticated)}
                  busy={busy}
                  sessions={sessions}
                  selectedSessionId={selectedSessionId}
                  observation={observation}
                  takeoverResult={takeoverResult}
                  apiFetch={apiFetch}
                  onSelectSession={selectBrowserSession}
                  onStartTakeover={(sid, reason) => {
                    const myAuthEpoch = authEpochRef.current;
                    const myBrowserEpoch = browserEpochRef.current;
                    return runAction("Human Takeover を開始しました。", async () => {
                      await apiFetch(`/v1/browser/sessions/${sid}/takeover/start`, {
                        method: "POST",
                        body: JSON.stringify({ reason }),
                      });
                      await refreshWorkspace();
                      const obs = await apiFetch<BrowserObservation>(`/v1/browser/sessions/${sid}/observation`);
                      if (authEpochRef.current === myAuthEpoch && browserEpochRef.current === myBrowserEpoch) {
                        setObservation(obs);
                      }
                    });
                  }}
                  onAuthenticate={(sid, payload) => {
                    const myAuthEpoch = authEpochRef.current;
                    const myBrowserEpoch = browserEpochRef.current;
                    return runAction("認証リクエストを実行しました。", async () => {
                      const res = await apiFetch<{ authStatus: string; authenticated: boolean; observation: string }>(
                        `/v1/browser/sessions/${sid}/takeover/authenticate`,
                        {
                          method: "POST",
                          body: JSON.stringify(payload),
                        },
                      );
                      if (authEpochRef.current === myAuthEpoch && browserEpochRef.current === myBrowserEpoch) {
                        setTakeoverResult(res);
                      }
                      await refreshWorkspace();
                    });
                  }}
                  onCompleteTakeover={(sid) =>
                    runAction("Human Takeover を完了しました（AGENT へ制御返還）。", async () => {
                      await apiFetch(`/v1/browser/sessions/${sid}/takeover/complete`, { method: "POST" });
                      await refreshWorkspace();
                    })
                  }
                  onAbortTakeover={(sid) =>
                    askConfirmation(
                      {
                        title: "Browser セッション破棄 (Abort)",
                        summary: `Browser Session ${sid.slice(0, 8)} を破棄し、関連する Takeover 状態を終了します。`,
                        details: [{ label: "Session ID", value: sid }],
                        warning: "破棄した Browser セッションは再開できません。",
                        confirmLabel: "セッション破棄を確定",
                        danger: true,
                      },
                      () =>
                        runAction("Browser セッションを破棄しました。", async () => {
                          await apiFetch(`/v1/browser/sessions/${sid}/takeover/abort`, { method: "POST" });
                          setObservation(null);
                          setTakeoverResult(null);
                          await refreshWorkspace();
                        }),
                    )
                  }
                />
              )}

              {subTab === "extraction" && (
                <ExtractionPreviewPanel authenticated={Boolean(session?.authenticated)} apiFetch={apiFetch} />
              )}

              {subTab === "automation" && (
                <>
                  <AutomationAndNotifyPanel
                    authenticated={Boolean(session?.authenticated)}
                    busy={busy}
                    watches={watches}
                    campaigns={campaigns}
                    campaignEventsText={campaignEventsText}
                    selectedCampaignId={selectedCampaignId}
                    bindings={bindings}
                    notifications={notifications}
                    watchPreview={watchPreview}
                    manualPreview={manualPreview}
                    onCreateWatch={(payload) =>
                      runAction("Watch を登録しました。", async () => {
                        await apiFetch("/v1/watches", { method: "POST", body: JSON.stringify(payload) });
                        await refreshWorkspace();
                      })
                    }
                    onDryRunWatch={(watchId, target) =>
                      runAction("Watch Dry-Run プレビューを取得しました（DB・外部送信なし）。", async () => {
                        const res = await apiFetch<{ preview: DryRunPreview }>(
                          `/v1/watches/${encodeURIComponent(watchId)}/trigger`,
                          {
                            method: "POST",
                            body: JSON.stringify({ ...target, dryRun: true }),
                          },
                        );
                        setWatchPreview(res.preview);
                      })
                    }
                    onTriggerWatch={(watchId, target) => {
                      const targetDesc = target.allConsentedBindings
                        ? "同意済み全 Binding"
                        : (() => {
                            const found = bindings.find((b) => b.id === target.bindingId);
                            return found ? `${found.label} (${found.redactedTarget})` : (target.bindingId ?? "-");
                          })();
                      return askConfirmation(
                        {
                          title: "Watch 通知の実送信確認",
                          summary: "Watch スロットを消費して外部通知 Outbox へ登録し、実送信を実行します。",
                          details: [
                            { label: "Watch ID", value: watchId },
                            { label: "送信先", value: targetDesc },
                          ],
                          warning: "実送信後は外部サーバーへの通知取り消しができません。",
                          confirmLabel: "実際に送信する",
                        },
                        () =>
                          runAction("Watch スロットを確定し通知 Outbox へ投入しました。", async () => {
                            await apiFetch(`/v1/watches/${encodeURIComponent(watchId)}/trigger`, {
                              method: "POST",
                              body: JSON.stringify({ ...target, dryRun: false, dispatch: true }),
                            });
                            setWatchPreview(null);
                            await refreshWorkspace();
                          }),
                      );
                    }}
                    onPauseWatch={(watchId) =>
                      runAction("Watch を一時停止しました。", async () => {
                        await apiFetch(`/v1/watches/${encodeURIComponent(watchId)}/pause`, { method: "POST" });
                        await refreshWorkspace();
                      })
                    }
                    onResumeWatch={(watchId) =>
                      runAction("Watch を再開しました。", async () => {
                        await apiFetch(`/v1/watches/${encodeURIComponent(watchId)}/resume`, { method: "POST" });
                        await refreshWorkspace();
                      })
                    }
                    onDeactivateWatch={(watchId) =>
                      runAction("Watch を終了しました。", async () => {
                        await apiFetch(`/v1/watches/${encodeURIComponent(watchId)}`, { method: "DELETE" });
                        await refreshWorkspace();
                      })
                    }
                    onCreateCampaign={(payload) =>
                      runAction("Campaign を開始しました。", async () => {
                        const res = await apiFetch<{ campaignId: string }>("/v1/campaigns", {
                          method: "POST",
                          body: JSON.stringify(payload),
                        });
                        await refreshWorkspace();
                        await loadCampaignEvents(res.campaignId);
                      })
                    }
                    onSelectCampaign={(cid) => {
                      void loadCampaignEvents(cid);
                    }}
                    onControlCampaign={(cid, action, expectedCv) =>
                      runAction(`Campaign ${action} を実行しました。`, async () => {
                        await apiFetch(`/v1/campaigns/${encodeURIComponent(cid)}/${action}`, {
                          method: "POST",
                          body: JSON.stringify({ expectedControlVersion: expectedCv }),
                        });
                        await refreshWorkspace();
                        await loadCampaignEvents(cid);
                      })
                    }
                    onSteerCampaign={(cid, expectedCv, newGoalRev, newGoalText) =>
                      runAction("Campaign Steer を実行しました。", async () => {
                        await apiFetch(`/v1/campaigns/${encodeURIComponent(cid)}/steer`, {
                          method: "POST",
                          body: JSON.stringify({
                            expectedControlVersion: expectedCv,
                            newGoalRevision: newGoalRev,
                            newGoalText: newGoalText || undefined,
                          }),
                        });
                        await refreshWorkspace();
                      })
                    }
                    onCreateBinding={(payload) =>
                      runAction("通知 Binding を暗号化保存しました。", async () => {
                        await apiFetch("/v1/notifications/bindings", { method: "POST", body: JSON.stringify(payload) });
                        await refreshWorkspace();
                      })
                    }
                    onToggleBindingConsent={(bindingId, granted) =>
                      runAction(granted ? "通知同意を付与しました。" : "通知同意を撤回しました。", async () => {
                        await apiFetch(`/v1/notifications/bindings/${bindingId}/consent`, {
                          method: "POST",
                          body: JSON.stringify({ granted }),
                        });
                        await refreshWorkspace();
                      })
                    }
                    onOptOutBinding={(bindingId) => {
                      const b = bindings.find((x) => x.id === bindingId);
                      return askConfirmation(
                        {
                          title: "通知 Binding Opt-Out 確認",
                          summary: "この通知 Binding を停止し、未配送の Outbox 通知をすべて抑止 (SUPPRESSED) します。",
                          details: [
                            { label: "Binding", value: b ? `${b.label} [${b.channel}]` : bindingId },
                            { label: "宛先", value: b?.redactedTarget ?? "-" },
                          ],
                          confirmLabel: "Opt-Out を確定",
                          danger: true,
                        },
                        () =>
                          runAction("通知 Opt-Out を記録しました。", async () => {
                            await apiFetch(`/v1/notifications/bindings/${bindingId}/opt-out`, { method: "POST" });
                            await refreshWorkspace();
                          }),
                      );
                    }}
                    onRevokeBinding={(bindingId) => {
                      const b = bindings.find((x) => x.id === bindingId);
                      return askConfirmation(
                        {
                          title: "通知 Binding 完全失効確認",
                          summary: "この通知 Binding を永久に失効させ、未配送の通知を抑止します。",
                          details: [
                            { label: "Binding", value: b ? `${b.label} [${b.channel}]` : bindingId },
                            { label: "宛先", value: b?.redactedTarget ?? "-" },
                          ],
                          warning: "失効 (Revoke) した Binding は再有効化できません。",
                          confirmLabel: "失効を確定",
                          danger: true,
                        },
                        () =>
                          runAction("通知 Binding を失効させました。", async () => {
                            await apiFetch(`/v1/notifications/bindings/${bindingId}`, { method: "DELETE" });
                            await refreshWorkspace();
                          }),
                      );
                    }}
                    onDryRunNotification={(payload) =>
                      runAction("通知 Dry-Run プレビューを取得しました（DB・外部送信なし）。", async () => {
                        const res = await apiFetch<{ preview: DryRunPreview }>("/v1/notifications", {
                          method: "POST",
                          body: JSON.stringify({ ...payload, dryRun: true }),
                        });
                        setManualPreview(res.preview);
                      })
                    }
                    onSendManualNotification={(payload) => {
                      const b = bindings.find((x) => x.id === payload.bindingId);
                      return askConfirmation(
                        {
                          title: "外部通知の実送信確認",
                          summary: "以下の設定で外部通知 Outbox に登録し、直ちに送信を実行します。",
                          details: [
                            {
                              label: "送信先",
                              value: b ? `${b.label} [${b.channel}] (${b.redactedTarget})` : payload.bindingId,
                            },
                            { label: "タイトル", value: payload.title },
                            { label: "優先度", value: payload.priority },
                          ],
                          warning: "外部チャネルへ実送信されます。内容と宛先に誤りがないか確認してください。",
                          confirmLabel: "実際に送信する",
                        },
                        () =>
                          runAction("通知 Outbox 登録と配送を実行しました。", async () => {
                            await apiFetch("/v1/notifications", {
                              method: "POST",
                              body: JSON.stringify({ ...payload, dryRun: false }),
                            });
                            setManualPreview(null);
                            await refreshWorkspace();
                          }),
                      );
                    }}
                    onDispatchNotifications={async () => {
                      setBusy(true);
                      setErrorMsg(null);
                      setStatusMsg(null);
                      let preview: {
                        pendingCount: number;
                        items: Array<{
                          intentId: string;
                          label: string;
                          channel: string;
                          redactedTarget: string;
                          title: string;
                          priority: string;
                        }>;
                      };
                      try {
                        const res = await apiFetch<{ preview: typeof preview }>("/v1/notifications/dispatch", {
                          method: "POST",
                          body: JSON.stringify({ dryRun: true }),
                        });
                        preview = res.preview;
                      } catch (err) {
                        setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
                        return false;
                      } finally {
                        setBusy(false);
                      }
                      if (preview.pendingCount === 0) {
                        setStatusMsg("現在、配送待ちの保留 Outbox 通知はありません (0 件)。");
                        return true;
                      }
                      const approvedIntentIds = preview.items.map((it) => it.intentId);
                      const detailRows: Array<{ label: string; value: string }> = [
                        { label: "対象件数", value: `${preview.pendingCount} 件` },
                        ...preview.items.slice(0, 8).map((it, idx) => ({
                          label: `宛先 ${idx + 1}`,
                          value: `${it.label} [${it.channel}] (${it.redactedTarget}) — ${it.title} (${it.priority})`,
                        })),
                      ];
                      if (preview.items.length > 8) {
                        detailRows.push({ label: "ほか", value: `${preview.items.length - 8} 件` });
                      }
                      return askConfirmation(
                        {
                          title: "保留 Outbox 一括配送の確認",
                          summary: `保留中の外部通知 ${preview.pendingCount} 件を以下の宛先へ一括送信します（プレビュー後に追加された通知は対象外です）。`,
                          details: detailRows,
                          warning: "実送信後は外部サーバーへの通知取り消しができません。対象と宛先を確認してください。",
                          confirmLabel: `${preview.pendingCount} 件を実際に送信する`,
                        },
                        () =>
                          (async () => {
                            let outCounts: { claimed?: number; SUPPRESSED?: number } | undefined;
                            const ok = await runAction("保留中の通知 Outbox を配送しました。", async () => {
                              const out = await apiFetch<{ counts?: { claimed?: number; SUPPRESSED?: number } }>(
                                "/v1/notifications/dispatch",
                                {
                                  method: "POST",
                                  body: JSON.stringify({ dryRun: false, intentIds: approvedIntentIds }),
                                },
                              );
                              outCounts = out.counts;
                              await refreshWorkspace();
                            });
                            if (
                              ok &&
                              outCounts &&
                              ((outCounts.claimed ?? 0) < approvedIntentIds.length || (outCounts.SUPPRESSED ?? 0) > 0)
                            ) {
                              setStatusMsg(
                                `保留中の通知 Outbox を配送しました（対象 ${approvedIntentIds.length} 件中 送信試行 ${outCounts.claimed ?? 0} 件・状態変化によるスキップ/抑止あり）。`,
                              );
                            }
                            return ok;
                          })(),
                      );
                    }}
                    onMarkRead={(notificationId) =>
                      runAction("通知を既読 (READ) にしました。", async () => {
                        await apiFetch(`/v1/notifications/${notificationId}/read`, { method: "POST" });
                        await refreshWorkspace();
                      })
                    }
                    onReconcileNotification={(notificationId, resolution, opts) => {
                      const execReconcile = () =>
                        runAction("通知 UNKNOWN 照合を実行しました。", async () => {
                          await apiFetch(`/v1/notifications/${encodeURIComponent(notificationId)}/reconcile`, {
                            method: "POST",
                            body: JSON.stringify({
                              resolution,
                              ...(opts?.providerReceiptRef ? { providerReceiptRef: opts.providerReceiptRef } : {}),
                              ...(opts?.confirmResend ? { confirmResend: true } : {}),
                              ...(opts?.dispatch ? { dispatch: true } : {}),
                            }),
                          });
                          await refreshWorkspace();
                        });
                      if (resolution === "resend") {
                        return askConfirmation(
                          {
                            title: "DELIVERY_UNKNOWN 通知の再送許可",
                            summary:
                              "到達不明 (DELIVERY_UNKNOWN) 状態の通知を明示的に許可して再送します。受信先で既に到達している場合、重複受信となる可能性があります。",
                            details: [{ label: "Notification ID", value: notificationId }],
                            warning: "相手先に届いていないことを確認した上で再送してください。",
                            confirmLabel: "許可して再送する",
                          },
                          execReconcile,
                        );
                      }
                      return execReconcile();
                    }}
                  />
                  <ChangeIntelligencePanel
                    authenticated={Boolean(session?.authenticated)}
                    busy={busy}
                    watches={watches}
                    detail={changeDetail}
                    preview={changePreview}
                    disabledReason={changeDisabledReason}
                    onLoadDetail={(watchId) =>
                      runAction("Watch 変化詳細を取得しました。", async () => {
                        try {
                          const res = await apiFetch<WatchChangeDetail>(
                            `/v1/watches/${encodeURIComponent(watchId)}/changes`,
                          );
                          setChangeDisabledReason(null);
                          setChangeDetail(res);
                        } catch (err) {
                          if (err instanceof ApiClientError && err.status === 503) {
                            setChangeDisabledReason(err.code);
                            setChangeDetail(null);
                          }
                          throw err;
                        }
                      })
                    }
                    onPreviewChange={(watchId, payload) =>
                      runAction("Change Preview を実行しました（通知送信なし）。", async () => {
                        try {
                          const res = await apiFetch<WatchChangePreviewResponse>(
                            `/v1/watches/${encodeURIComponent(watchId)}/changes/preview`,
                            { method: "POST", body: JSON.stringify(payload) },
                          );
                          setChangeDisabledReason(null);
                          setChangePreview(res);
                        } catch (err) {
                          if (err instanceof ApiClientError && err.status === 503) {
                            setChangeDisabledReason(err.code);
                          }
                          throw err;
                        }
                      })
                    }
                    onRebaseline={(watchId, expectedVersion, payload) =>
                      runAction("Baseline を手動再設定しました。", async () => {
                        await apiFetch(`/v1/watches/${encodeURIComponent(watchId)}/changes/rebaseline`, {
                          method: "POST",
                          headers: { "If-Match": String(expectedVersion) },
                          body: JSON.stringify(payload),
                        });
                        const refreshed = await apiFetch<WatchChangeDetail>(
                          `/v1/watches/${encodeURIComponent(watchId)}/changes`,
                        );
                        setChangeDetail(refreshed);
                        setChangePreview(null);
                      })
                    }
                  />
                </>
              )}

              {subTab === "connectors" && (
                <ConnectorPanel
                  authenticated={Boolean(session?.authenticated)}
                  busy={busy}
                  enabled={connectorsEnabled}
                  disabledReason={connectorsDisabledReason}
                  vaultConfigured={connectorsVaultConfigured}
                  vaultDisabledReason={connectorsVaultDisabledReason}
                  oauthEnabled={connectorsOAuthEnabled}
                  oauthDisabledReason={connectorsOAuthDisabledReason}
                  providers={connectorProviders}
                  oauthStartByProvider={connectorOAuthStarts}
                  testResultByProvider={connectorTestResults}
                  onStageProvider={(providerId) =>
                    runAction(`Connector ${providerId} を Stage しました。`, async () => {
                      await apiFetch("/v1/connectors/manifests/stage", {
                        method: "POST",
                        body: JSON.stringify({ providerId }),
                      });
                      await refreshWorkspace();
                    })
                  }
                  onReviewProvider={(providerId, version, expectedDigest, approved, tosApproved) =>
                    runAction(`Connector ${providerId} を Review しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/review`, {
                        method: "POST",
                        body: JSON.stringify({ version, expectedDigest, approved, tosApproved }),
                      });
                      await refreshWorkspace();
                    })
                  }
                  onActivateProvider={(providerId, version, expectedDigest, expectedRevision) =>
                    runAction(`Connector ${providerId} を Activate しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/activate`, {
                        method: "POST",
                        body: JSON.stringify({ version, expectedDigest, expectedRevision }),
                      });
                      await refreshWorkspace();
                    })
                  }
                  onPublishProvider={(providerId, version, expectedDigest, expectedRevision) =>
                    runAction(`Connector ${providerId} を Publish しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/publish`, {
                        method: "POST",
                        body: JSON.stringify({ version, expectedDigest, expectedRevision }),
                      });
                      await refreshWorkspace();
                    })
                  }
                  onEnableProvider={(providerId) =>
                    runAction(`Connector ${providerId} を有効化しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/enable`, {
                        method: "POST",
                      });
                      await refreshWorkspace();
                    })
                  }
                  onDisableProvider={(providerId) =>
                    runAction(`Connector ${providerId} を無効化しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/disable`, {
                        method: "POST",
                      });
                      await refreshWorkspace();
                    })
                  }
                  onRevokeProvider={(providerId) =>
                    runAction(`Connector ${providerId} の資格情報を失効 (REVOKED) しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/revoke`, {
                        method: "POST",
                        body: JSON.stringify({ revokeManifest: false }),
                      });
                      await refreshWorkspace();
                    })
                  }
                  onTestProvider={(providerId, operationId) =>
                    runAction(`Connector ${providerId} 接続テストを実行しました。`, async () => {
                      const res = await apiFetch<ConnectorTestResult>(
                        `/v1/connectors/providers/${encodeURIComponent(providerId)}/test`,
                        {
                          method: "POST",
                          body: JSON.stringify(operationId ? { operationId } : {}),
                        },
                      );
                      setConnectorTestResults((prev) => ({ ...prev, [providerId]: res }));
                      await refreshWorkspace();
                    })
                  }
                  onStartOAuth={(providerId, redirectUri, requestedScopes) =>
                    runAction(`Connector ${providerId} OAuth PKCE を開始しました。`, async () => {
                      const res = await apiFetch<ConnectorOAuthStartResult>(
                        `/v1/connectors/providers/${encodeURIComponent(providerId)}/oauth/start`,
                        {
                          method: "POST",
                          body: JSON.stringify({ redirectUri, requestedScopes }),
                        },
                      );
                      setConnectorOAuthStarts((prev) => ({ ...prev, [providerId]: res }));
                    })
                  }
                  onCompleteOAuth={(providerId, state, code, redirectUri) =>
                    runAction(`Connector ${providerId} OAuth 認証を完了しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/oauth/callback`, {
                        method: "POST",
                        body: JSON.stringify({ state, code, redirectUri }),
                      });
                      await refreshWorkspace();
                    })
                  }
                  onBindApiKey={(providerId, apiKey, headerName, headerPrefix, grantedScopes) =>
                    runAction(`Connector ${providerId} API キーを Vault に保存しました。`, async () => {
                      await apiFetch(`/v1/connectors/providers/${encodeURIComponent(providerId)}/credentials`, {
                        method: "POST",
                        body: JSON.stringify({
                          credentialType: "api_key",
                          apiKey,
                          headerName,
                          headerPrefix,
                          grantedScopes,
                        }),
                      });
                      await refreshWorkspace();
                    })
                  }
                />
              )}

              {subTab === "events" && (
                <EventSubscriptionsPanel
                  authenticated={Boolean(session?.authenticated)}
                  busy={busy}
                  enabled={eventsEnabled}
                  disabledReason={eventsDisabledReason}
                  dispatchMode={eventDispatchMode}
                  workerHealth={eventWorkerHealth}
                  stats={eventStats}
                  selectedSubStats={selectedEventSubStats}
                  subscriptions={eventSubs}
                  selectedSubId={selectedEventSubId}
                  ingressReceipts={eventIngressReceipts}
                  dispatchReceipts={eventDispatchReceipts}
                  lastIssuedSecret={lastIssuedEventSecret}
                  lastDryRunResult={lastEventDryRun}
                  onSelectSub={(subscriptionId) => {
                    setSelectedEventSubId(subscriptionId);
                    setLastEventDryRun(null);
                    void apiFetch<{
                      ingress: EventIngressReceiptItem[];
                      dispatches: EventDispatchReceiptItem[];
                      stats?: EventQueueStats;
                    }>(
                      `/v1/events/subscriptions/${encodeURIComponent(subscriptionId)}/deliveries`,
                    )
                      .then((res) => {
                        setEventIngressReceipts(res.ingress);
                        setEventDispatchReceipts(res.dispatches);
                        setSelectedEventSubStats(res.stats ?? null);
                      })
                      .catch(() => {
                        setEventIngressReceipts([]);
                        setEventDispatchReceipts([]);
                        setSelectedEventSubStats(null);
                      });
                  }}
                  onCreateSub={(payload) =>
                    runAction("Event Subscription を作成しました。", async () => {
                      const res = await apiFetch<{ subscription: EventSubscriptionItem; signingSecret: string | null }>(
                        "/v1/events/subscriptions",
                        { method: "POST", body: JSON.stringify(payload) },
                      );
                      setLastIssuedEventSecret(res.signingSecret ?? null);
                      setSelectedEventSubId(res.subscription.subscriptionId);
                      await refreshWorkspace();
                    })
                  }
                  onActionSub={(subscriptionId, action) =>
                    runAction(`Subscription を ${action} しました。`, async () => {
                      if (action === "delete") {
                        await apiFetch(`/v1/events/subscriptions/${encodeURIComponent(subscriptionId)}`, {
                          method: "DELETE",
                        });
                      } else if (action === "rotate") {
                        const res = await apiFetch<{ signingSecret: string }>(
                          `/v1/events/subscriptions/${encodeURIComponent(subscriptionId)}/rotate-secret`,
                          { method: "POST", body: JSON.stringify({}) },
                        );
                        setLastIssuedEventSecret(res.signingSecret);
                      } else {
                        await apiFetch(`/v1/events/subscriptions/${encodeURIComponent(subscriptionId)}/${action}`, {
                          method: "POST",
                        });
                      }
                      await refreshWorkspace();
                    })
                  }
                  onDryRunSub={(subscriptionId, eventType, payloadJson) =>
                    runAction("Dry-Run を評価しました。", async () => {
                      const parsedPayload = JSON.parse(payloadJson) as Record<string, unknown>;
                      const res = await apiFetch<Record<string, unknown>>(
                        `/v1/events/subscriptions/${encodeURIComponent(subscriptionId)}/dry-run`,
                        { method: "POST", body: JSON.stringify({ eventType, payload: parsedPayload }) },
                      );
                      setLastEventDryRun(JSON.stringify(res, null, 2));
                    })
                  }
                  onDispatchPendingSub={(subscriptionId) =>
                    runAction("保留イベントを手動ディスパッチしました。", async () => {
                      await apiFetch(
                        `/v1/events/subscriptions/${encodeURIComponent(subscriptionId)}/dispatch-pending`,
                        { method: "POST" },
                      );
                      await refreshWorkspace();
                    })
                  }
                />
              )}

              {subTab === "development" && (
                <DevelopmentPanel
                  apiFetch={apiFetch}
                  projects={devProjects}
                  selectedProjectId={selectedDevProjectId}
                  cycles={devCycles}
                  selectedCycleId={selectedDevCycleId}
                  designs={devDesigns}
                  debugFindings={devDebugFindings}
                  prRecords={devPrRecords}
                  busy={busy}
                  onSelectProject={(projectId) => {
                    setSelectedDevProjectId(projectId);
                    setSelectedDevCycleId(null);
                    setDevDesigns([]);
                    setDevDebugFindings([]);
                    const myAuth = authEpochRef.current;
                    const myDev = devEpochRef.current + 1;
                    devEpochRef.current = myDev;
                    devAbortRef.current?.abort();
                    const ctrl = new AbortController();
                    devAbortRef.current = ctrl;
                    void apiFetch<{ cycles: DevCycleItem[]; prRecords: DevPrRecordItem[] }>(
                      `/v1/development/projects/${encodeURIComponent(projectId)}`,
                      { signal: ctrl.signal },
                    )
                      .then((res) => {
                        if (authEpochRef.current !== myAuth || devEpochRef.current !== myDev || ctrl.signal.aborted) {
                          return;
                        }
                        setDevCycles(res.cycles);
                        setDevPrRecords(res.prRecords);
                      })
                      .catch((err) => {
                        if (ctrl.signal.aborted) return;
                        setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
                      });
                  }}
                  onSelectCycle={(cycleId) => {
                    setSelectedDevCycleId(cycleId);
                    const myAuth = authEpochRef.current;
                    const myDev = devEpochRef.current + 1;
                    devEpochRef.current = myDev;
                    devAbortRef.current?.abort();
                    const ctrl = new AbortController();
                    devAbortRef.current = ctrl;
                    void apiFetch<{ designDecisions: DevDesignDecisionItem[]; debugFindings: DevDebugFindingItem[] }>(
                      `/v1/development/cycles/${encodeURIComponent(cycleId)}`,
                      { signal: ctrl.signal },
                    )
                      .then((res) => {
                        if (authEpochRef.current !== myAuth || devEpochRef.current !== myDev || ctrl.signal.aborted) {
                          return;
                        }
                        setDevDesigns(res.designDecisions);
                        setDevDebugFindings(res.debugFindings);
                      })
                      .catch((err) => {
                        if (ctrl.signal.aborted) return;
                        setErrorMsg(err instanceof ApiClientError ? `${err.status} (${err.code})` : String(err));
                      });
                  }}
                  onStartCycle={(payload) =>
                    runAction("自律開発サイクルを実行しました。", async () => {
                      const res = await apiFetch<{ cycleId: string }>("/v1/development/cycles", {
                        method: "POST",
                        body: JSON.stringify(payload),
                      });
                      setSelectedDevCycleId(res.cycleId);
                      await refreshWorkspace();
                    })
                  }
                  onCreateProject={(payload) =>
                    runAction("開発プロジェクトを登録しました。", async () => {
                      const res = await apiFetch<{ project: DevProjectItem }>("/v1/development/projects", {
                        method: "POST",
                        body: JSON.stringify(payload),
                      });
                      setSelectedDevProjectId(res.project.id);
                      await refreshWorkspace();
                    })
                  }
                  onSelectDesignCandidate={(cycleId, designRevision, candidateId) =>
                    runAction("Design 候補を選択しました。", async () => {
                      await apiFetch(`/v1/development/cycles/${encodeURIComponent(cycleId)}/design-decision`, {
                        method: "POST",
                        body: JSON.stringify({ designRevision, selectedCandidateId: candidateId }),
                      });
                      const detail = await apiFetch<{
                        designDecisions: DevDesignDecisionItem[];
                        debugFindings: DevDebugFindingItem[];
                      }>(`/v1/development/cycles/${encodeURIComponent(cycleId)}`);
                      setDevDesigns(detail.designDecisions);
                      setDevDebugFindings(detail.debugFindings);
                    })
                  }
                  onDecideDemo={(cycleId, designRevision, decision, demoSnapshotDigest, feedbackText) =>
                    askConfirmation(
                      {
                        title: `Demo 判定の確認 (${decision})`,
                        summary: `Design Rev ${designRevision} の Demo に対して ${decision} を記録します。`,
                        details: [
                          { label: "Cycle", value: cycleId },
                          { label: "Snapshot Digest", value: demoSnapshotDigest.slice(0, 16) },
                          { label: "判定", value: decision },
                        ],
                        warning:
                          "この操作は UI Demo 合意の記録のみです。外部 Git Push・PR 作成・デプロイの Tool 承認にはなりません。",
                        confirmLabel: `${decision} を確定`,
                        danger: decision === "REJECTED",
                      },
                      () =>
                        runAction(`Demo 判定 (${decision}) を記録しました。`, async () => {
                          await apiFetch(`/v1/development/cycles/${encodeURIComponent(cycleId)}/demo-decision`, {
                            method: "POST",
                            body: JSON.stringify({
                              designRevision,
                              decision,
                              demoSnapshotDigest,
                              feedback: feedbackText,
                            }),
                          });
                          const detail = await apiFetch<{
                            designDecisions: DevDesignDecisionItem[];
                            debugFindings: DevDebugFindingItem[];
                          }>(`/v1/development/cycles/${encodeURIComponent(cycleId)}`);
                          setDevDesigns(detail.designDecisions);
                          setDevDebugFindings(detail.debugFindings);
                        }),
                    )
                  }
                  onReconcilePr={(prRecordId) =>
                    runAction("PR 状態を読み取り専用で照合 (Reconcile) しました。", async () => {
                      await apiFetch(`/v1/development/prs/${encodeURIComponent(prRecordId)}/reconcile`, {
                        method: "POST",
                      });
                      if (selectedDevProjectId) {
                        const res = await apiFetch<{ cycles: DevCycleItem[]; prRecords: DevPrRecordItem[] }>(
                          `/v1/development/projects/${encodeURIComponent(selectedDevProjectId)}`,
                        );
                        setDevPrRecords(res.prRecords);
                      }
                    })
                  }
                  onGuardianCheckPr={(prRecordId) =>
                    runAction("PR Guardian による CI・競合点検を実行しました。", async () => {
                      await apiFetch(`/v1/development/prs/${encodeURIComponent(prRecordId)}/guardian-check`, {
                        method: "POST",
                      });
                      if (selectedDevProjectId) {
                        const res = await apiFetch<{ cycles: DevCycleItem[]; prRecords: DevPrRecordItem[] }>(
                          `/v1/development/projects/${encodeURIComponent(selectedDevProjectId)}`,
                        );
                        setDevPrRecords(res.prRecords);
                      }
                    })
                  }
                  onStopCycle={(cycleId) =>
                    askConfirmation(
                      {
                        title: "開発サイクルの安全停止",
                        summary: `開発サイクル ${cycleId} を停止 (BLOCKED) します。`,
                        details: [{ label: "Cycle", value: cycleId }],
                        warning: "未確定の外部効果 (UNKNOWN) がある場合は停止できず、照合 (Reconcile) が必要です。",
                        confirmLabel: "停止を確定",
                        danger: true,
                      },
                      () =>
                        runAction("開発サイクルを停止しました。", async () => {
                          const stopped = await apiFetch<{ cycle: DevCycleItem }>(
                            `/v1/development/cycles/${encodeURIComponent(cycleId)}/stop`,
                            {
                              method: "POST",
                              body: JSON.stringify({ reason: "USER_STOP_REQUESTED" }),
                            },
                          );
                          setDevCycles((prev) =>
                            prev.map((item) => (item.id === cycleId ? stopped.cycle : item)),
                          );
                        }),
                    )
                  }
                />
              )}

              {subTab === "device" && (
                <DeviceControlPanel
                  capabilities={deviceCapabilities}
                  devices={devices}
                  selectedDeviceId={selectedDeviceId}
                  selectedDevice={selectedDevice}
                  consents={deviceConsents}
                  dispatches={deviceDispatches}
                  unknownCount={deviceUnknownCount}
                  busy={busy}
                  onRefresh={() => runAction("端末状態を更新しました。", refreshDevices)}
                  onSelectDevice={async (deviceId) => {
                    await runAction("端末詳細を読み込みました。", () => loadDeviceDetail(deviceId));
                  }}
                  onStartPairing={async (displayName, origin) => {
                    let created: { pairingId: string; deviceId: string; pairingTokenHex: string } | null = null;
                    await runAction("端末ペアリングを開始しました。", async () => {
                      created = await apiFetch<{
                        pairingId: string;
                        deviceId: string;
                        pairingTokenHex: string;
                      }>("/v1/devices/pair/start", {
                        method: "POST",
                        body: JSON.stringify({ displayName, origin }),
                      });
                    });
                    return created;
                  }}
                  onApprovePairing={(pairingId, verificationCode) =>
                    runAction("端末ペアリングを承認しました。", async () => {
                      await apiFetch("/v1/devices/pair/approve", {
                        method: "POST",
                        body: JSON.stringify({ pairingId, verificationCode }),
                      });
                      await refreshDevices();
                    })
                  }
                  onUpdateConsent={(deviceId, capabilityKind, granted, targetScope, ttlSeconds) =>
                    runAction("端末同意を更新しました。", async () => {
                      await apiFetch(`/v1/devices/${encodeURIComponent(deviceId)}/consents`, {
                        method: "POST",
                        body: JSON.stringify({ capabilityKind, granted, targetScope, ttlSeconds }),
                      });
                      await loadDeviceDetail(deviceId);
                    })
                  }
                  onControlDevice={(deviceId, action) => {
                    const exec = () =>
                      runAction(`Device ${action} を実行しました。`, async () => {
                        await apiFetch(`/v1/devices/${encodeURIComponent(deviceId)}/${action}`, {
                          method: "POST",
                        });
                        await refreshDevices();
                      });
                    if (action === "emergency-stop" || action === "revoke") {
                      return askConfirmation(
                        {
                          title: action === "revoke" ? "端末失効 (Revoke)" : "端末緊急停止 (Emergency Stop)",
                          summary:
                            action === "revoke"
                              ? `端末 ${deviceId.slice(0, 8)} のペアリングと同意を永久失効します。`
                              : `端末 ${deviceId.slice(0, 8)} を即座に緊急停止し、全同意を停止します。`,
                          confirmLabel: action === "revoke" ? "失効を実行" : "緊急停止を実行",
                          danger: true,
                        },
                        exec,
                      );
                    }
                    return exec();
                  }}
                />
              )}

              {subTab === "artifacts" && (
                <ArtifactGeneratorPanel authenticated={Boolean(session?.authenticated)} apiFetch={apiFetch} />
              )}

              {subTab === "intelligence" && (
                <IntelligencePanel
                  status={intelStatus}
                  analysis={intelAnalysis}
                  mappings={intelMappings}
                  reliabilityProfiles={intelProfiles}
                  radarResult={intelRadar}
                  busy={busy}
                  onRefresh={() =>
                    runAction("Intelligence 状態を取得しました。", async () => {
                      const st = await apiFetch<IntelligenceStatus>("/v1/intelligence/status");
                      setIntelStatus(st);
                      if (st.enabled) {
                        const [mRes, rRes] = await Promise.all([
                          apiFetch<{ mappings: IntelligenceEntityMapping[] }>("/v1/intelligence/mappings"),
                          apiFetch<{ profiles: IntelligenceReliabilityProfile[] }>("/v1/intelligence/reliability"),
                        ]);
                        setIntelMappings(mRes.mappings);
                        setIntelProfiles(rRes.profiles);
                      }
                    })
                  }
                  onAnalyze={(payload) =>
                    runAction("Intelligence 分析を完了しました。", async () => {
                      const res = await apiFetch<IntelligenceAnalysisResult>("/v1/intelligence/analyze", {
                        method: "POST",
                        body: JSON.stringify(payload),
                      });
                      setIntelAnalysis(res);
                      const [mRes, rRes] = await Promise.all([
                        apiFetch<{ mappings: IntelligenceEntityMapping[] }>("/v1/intelligence/mappings"),
                        apiFetch<{ profiles: IntelligenceReliabilityProfile[] }>("/v1/intelligence/reliability"),
                      ]);
                      setIntelMappings(mRes.mappings);
                      setIntelProfiles(rRes.profiles);
                    })
                  }
                  onOverrideMapping={(mappingId, expectedRevision, action, reason, secondConfirmation) =>
                    runAction(`Mapping を ${action} に更新しました。`, async () => {
                      await apiFetch(`/v1/intelligence/mappings/${encodeURIComponent(mappingId)}/override`, {
                        method: "POST",
                        body: JSON.stringify({ expectedRevision, action, reason, secondConfirmation }),
                      });
                      const mRes = await apiFetch<{ mappings: IntelligenceEntityMapping[] }>("/v1/intelligence/mappings");
                      setIntelMappings(mRes.mappings);
                    })
                  }
                  onRunRadar={(payload) =>
                    runAction("Opportunity Radar を実行しました。", async () => {
                      const res = await apiFetch<IntelligenceRadarResult>("/v1/intelligence/radar/plan", {
                        method: "POST",
                        body: JSON.stringify(payload),
                      });
                      setIntelRadar(res);
                    })
                  }
                />
              )}
            </Suspense>
          )}
        </div>

        <CapabilitiesBanner capabilities={capabilities} />
      </div>
      <ConfirmDialog
        key={confirmReq?.requestId ?? "none"}
        request={confirmReq}
        busy={busy}
        onClose={handleConfirmClose}
      />
    </section>
  );
}
