import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  type BrowserSessionItem,
  type CreateLiveObservationResponse,
  type LiveObserveState,
  type LiveObserveStatusResponse,
  type LiveObserveTab,
} from "../api/client";

type Props = {
  authenticated: boolean;
  taskId: string | null;
  sessions: BrowserSessionItem[];
  preferredSessionId?: string | null;
  showTakeoverButton?: boolean;
  apiFetch?: <T>(path: string, init?: RequestInit) => Promise<T>;
  onOpenTakeover?: (sessionId: string) => void;
};

type FrameMeta = {
  type: "frame";
  sessionId: string;
  subscriptionId: string;
  tabId: string;
  frameSeq: number;
  capturedAt: string;
  width: number;
  height: number;
  mimeType: string;
  sessionGeneration: number;
  pageGeneration: number;
  privacyState: string;
  safeOrigin: string | null;
};

type StatusMessage = {
  type: "status";
  sessionId?: string;
  subscriptionId?: string;
  state: string;
  reason?: string | null;
  tabId?: string;
  safeOrigin?: string | null;
  pageGeneration?: number;
  wipeFrame?: boolean;
  timestamp?: string;
};

function describeReason(reason: string | null): string | null {
  if (!reason) return null;
  switch (reason) {
    case "LIVE_OBSERVATION_UNAVAILABLE":
    case "BROWSER_LIVE_OBSERVE_DISABLED":
      return `${reason}（サーバー設定でライブ表示機能が無効です）`;
    case "BROWSER_LIVE_OBSERVE_PRODUCTION_DISABLED":
      return `${reason}（本番プロファイルではライブ表示は無効です）`;
    case "BROWSER_WORKER_OBSERVE_UNWIRED":
      return `${reason}（ToolGateway / Browser Worker リレーが未接続です）`;
    case "LIVE_PRODUCER_UNAVAILABLE":
      return `${reason}（Browser Worker 上にアクティブなライブセッションがありません）`;
    case "HUMAN_TAKEOVER_ACTIVE":
    case "HUMAN_TAKEOVER":
      return `${reason}（Human Takeover 中のためライブ観測を停止しています）`;
    case "SLOW_CONSUMER":
      return `${reason}（受信遅延が上限を超えたためライブ配信を切断しました）`;
    case "BROWSER_WORKER_SESSION_MISSING":
      return `${reason}（Browser Worker の対象セッションが終了または再起動されました）`;
    case "FRAME_TIMEOUT":
      return `${reason}（フレーム受信がタイムアウトしました）`;
    default:
      return reason;
  }
}

const STALE_TIMEOUT_MS = 5500;

function mapServerStatus(rawState: string): LiveObserveState {
  switch (rawState) {
    case "CONNECTING":
    case "REQUESTED":
      return "CONNECTING";
    case "LIVE":
      return "LIVE";
    case "STALE":
      return "STALE";
    case "PRIVACY_BLOCKED":
      return "PRIVACY_BLOCKED";
    case "DISCONNECTED":
      return "DISCONNECTED";
    case "ENDED":
    case "REVOKE_PENDING":
    case "BLOCKED_UNSAFE":
      return "ENDED";
    default:
      return "UNAVAILABLE";
  }
}

function makeIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `obs-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function buildWsUrl(wsPath: string): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}${wsPath}`;
}

export default function BrowserLiveObservationPanel({
  authenticated,
  taskId,
  sessions,
  preferredSessionId = null,
  showTakeoverButton = true,
  apiFetch,
  onOpenTakeover,
}: Props) {
  const taskSessions = useMemo(
    () => (taskId ? sessions.filter((s) => s.taskId === taskId) : []),
    [sessions, taskId],
  );
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [isOpen, setIsOpen] = useState(false);
  const [obsState, setObsState] = useState<LiveObserveState>("UNAVAILABLE");
  const [statusReason, setStatusReason] = useState<string | null>(null);
  const [capabilityStatus, setCapabilityStatus] = useState<{
    checked: boolean;
    available: boolean;
    reason: string | null;
  }>({ checked: false, available: false, reason: null });
  const [tabs, setTabs] = useState<LiveObserveTab[]>([]);
  const [activeTabId, setActiveTabId] = useState<string>("tab-1");
  const [safeOrigin, setSafeOrigin] = useState<string | null>(null);
  const [lastCapturedAt, setLastCapturedAt] = useState<string | null>(null);
  const [frameSeq, setFrameSeq] = useState<number>(0);
  const [frameUrl, setFrameUrl] = useState<string | null>(null);
  const [paused, setPaused] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [subscriptionId, setSubscriptionId] = useState<string | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const objectUrlRef = useRef<string | null>(null);
  const staleTimerRef = useRef<number | null>(null);
  const connectEpochRef = useRef(0);
  const activeSubRef = useRef<string | null>(null);
  const activeStreamSessionIdRef = useRef<string | null>(null);
  const activeTabRef = useRef<string>("tab-1");
  const minPageGenRef = useRef<number>(0);
  const pausedRef = useRef(false);
  const isOpenRef = useRef(false);
  isOpenRef.current = isOpen;
  const apiFetchRef = useRef(apiFetch);
  apiFetchRef.current = apiFetch;

  const activeSession = useMemo(() => {
    if (taskSessions.length === 0) return null;
    if (preferredSessionId) {
      const pref = taskSessions.find((s) => s.id === preferredSessionId);
      if (pref) return pref;
    }
    if (selectedSessionId) {
      const found = taskSessions.find((s) => s.id === selectedSessionId);
      if (found) return found;
    }
    return taskSessions.find((s) => s.state !== "CLOSED") ?? taskSessions[0];
  }, [taskSessions, preferredSessionId, selectedSessionId]);

  const wipeFrame = useCallback(() => {
    if (objectUrlRef.current) {
      URL.revokeObjectURL(objectUrlRef.current);
      objectUrlRef.current = null;
    }
    setFrameUrl(null);
  }, []);

  const clearStaleTimer = useCallback(() => {
    if (staleTimerRef.current !== null) {
      window.clearTimeout(staleTimerRef.current);
      staleTimerRef.current = null;
    }
  }, []);

  const resetStaleTimer = useCallback(() => {
    clearStaleTimer();
    if (pausedRef.current) return;
    staleTimerRef.current = window.setTimeout(() => {
      wipeFrame();
      setObsState((prev) => (prev === "LIVE" || prev === "CONNECTING" ? "STALE" : prev));
      setStatusReason("FRAME_TIMEOUT");
    }, STALE_TIMEOUT_MS);
  }, [clearStaleTimer, wipeFrame]);

  const disconnectStream = useCallback(
    async (notifyClose: boolean) => {
      connectEpochRef.current += 1;
      clearStaleTimer();
      const ws = wsRef.current;
      wsRef.current = null;
      if (ws) {
        try {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: "close" }));
          }
          ws.close();
        } catch {
          // ignore close errors
        }
      }
      const prevSub = activeSubRef.current;
      const prevSid = activeStreamSessionIdRef.current;
      activeSubRef.current = null;
      activeStreamSessionIdRef.current = null;
      setSubscriptionId(null);
      wipeFrame();
      const fetchFn = apiFetchRef.current;
      if (notifyClose && prevSub && prevSid && fetchFn) {
        try {
          await fetchFn(`/v1/browser/sessions/${prevSid}/observations/${prevSub}/close`, { method: "POST" });
        } catch {
          // best effort close
        }
      }
    },
    [clearStaleTimer, wipeFrame],
  );

  useEffect(() => {
    void disconnectStream(false);
    setIsOpen(false);
    setObsState("UNAVAILABLE");
    setStatusReason(null);
    setTabs([]);
    setLastCapturedAt(null);
    setFrameSeq(0);
    setPaused(false);
    pausedRef.current = false;
    setExpanded(false);
    minPageGenRef.current = 0;
  }, [taskId, preferredSessionId, disconnectStream]);

  useEffect(() => {
    return () => {
      void disconnectStream(false);
    };
  }, [disconnectStream]);

  const activeSessionId = activeSession?.id ?? null;
  useEffect(() => {
    if (!authenticated || !apiFetch || !activeSessionId) {
      setCapabilityStatus({ checked: false, available: false, reason: null });
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const dto = await apiFetch<LiveObserveStatusResponse>(
          `/v1/browser/sessions/${activeSessionId}/live-observation`,
        );
        if (cancelled) return;
        setCapabilityStatus({
          checked: true,
          available: Boolean(dto.observationAvailable),
          reason: dto.blockReason ?? null,
        });
        if (!isOpenRef.current) {
          setTabs(dto.tabs ?? []);
          if (dto.activeTabId) {
            setActiveTabId(dto.activeTabId);
            activeTabRef.current = dto.activeTabId;
          }
          setStatusReason(dto.blockReason ?? null);
        }
      } catch (err) {
        if (cancelled) return;
        const reason = err instanceof ApiClientError ? err.code : "LIVE_OBSERVATION_UNAVAILABLE";
        setCapabilityStatus({ checked: true, available: false, reason });
        if (!isOpenRef.current) {
          setStatusReason(reason);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [authenticated, apiFetch, activeSessionId, activeSession?.mode, activeSession?.state]);

  useEffect(() => {
    if (!expanded) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setExpanded(false);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [expanded]);

  const startObservation = useCallback(
    async (targetSessionId: string) => {
      if (!authenticated || !apiFetch) {
        setObsState("UNAVAILABLE");
        setStatusReason("UNAUTHENTICATED");
        return;
      }
      await disconnectStream(true);
      const myEpoch = connectEpochRef.current + 1;
      connectEpochRef.current = myEpoch;
      const isStaleAttempt = () => connectEpochRef.current !== myEpoch;

      setIsOpen(true);
      setObsState("CONNECTING");
      setStatusReason(null);
      setPaused(false);
      pausedRef.current = false;
      wipeFrame();

      try {
        const statusDto = await apiFetch<LiveObserveStatusResponse>(
          `/v1/browser/sessions/${targetSessionId}/live-observation`,
        );
        if (isStaleAttempt()) return;
        setTabs(statusDto.tabs ?? []);
        const initialTab = statusDto.activeTabId || statusDto.tabs?.[0]?.tabId || "tab-1";
        setActiveTabId(initialTab);
        activeTabRef.current = initialTab;
        const foundTab = statusDto.tabs?.find((t) => t.tabId === initialTab);
        setSafeOrigin(foundTab?.safeOrigin ?? null);

        if (!statusDto.observationAvailable) {
          setCapabilityStatus({
            checked: true,
            available: false,
            reason: statusDto.blockReason ?? "OBSERVATION_UNAVAILABLE",
          });
          setObsState("UNAVAILABLE");
          setStatusReason(statusDto.blockReason ?? "OBSERVATION_UNAVAILABLE");
          return;
        }
        setCapabilityStatus({ checked: true, available: true, reason: null });

        const created = await apiFetch<CreateLiveObservationResponse>(
          `/v1/browser/sessions/${targetSessionId}/observations`,
          {
            method: "POST",
            headers: { "Idempotency-Key": makeIdempotencyKey() },
            body: JSON.stringify({ tabId: initialTab }),
          },
        );
        if (isStaleAttempt()) return;

        activeSubRef.current = created.subscriptionId;
        activeStreamSessionIdRef.current = created.sessionId;
        setSubscriptionId(created.subscriptionId);
        activeTabRef.current = created.tabId;
        setActiveTabId(created.tabId);
        minPageGenRef.current = created.pageGeneration;

        const ws = new WebSocket(buildWsUrl(created.wsPath), [
          created.subprotocol,
          `observe-ticket.${created.ticket}`,
        ]);
        ws.binaryType = "arraybuffer";
        wsRef.current = ws;

        ws.onopen = () => {
          if (isStaleAttempt()) {
            ws.close();
            return;
          }
          resetStaleTimer();
        };

        ws.onmessage = (event) => {
          if (isStaleAttempt()) return;
          if (typeof event.data === "string") {
            try {
              const msg = JSON.parse(event.data) as StatusMessage | { type: "error"; code?: string } | { type: "pong" };
              if (msg.type === "status") {
                const nextState = mapServerStatus(msg.state);
                if (msg.wipeFrame || nextState !== "LIVE") {
                  wipeFrame();
                }
                if (msg.tabId) {
                  activeTabRef.current = msg.tabId;
                  setActiveTabId(msg.tabId);
                }
                if (typeof msg.pageGeneration === "number" && msg.pageGeneration > minPageGenRef.current) {
                  minPageGenRef.current = msg.pageGeneration;
                }
                if (msg.safeOrigin !== undefined) {
                  setSafeOrigin(msg.safeOrigin);
                }
                if (msg.state === "PAUSED") {
                  clearStaleTimer();
                  setObsState("LIVE");
                  setStatusReason("VIEWER_PAUSED");
                } else {
                  setObsState(nextState);
                  setStatusReason(msg.reason ?? null);
                  if (nextState === "ENDED" || nextState === "PRIVACY_BLOCKED") {
                    clearStaleTimer();
                  }
                }
              } else if (msg.type === "error") {
                wipeFrame();
                setObsState("DISCONNECTED");
                setStatusReason(msg.code ?? "STREAM_ERROR");
              }
            } catch {
              // ignore malformed control text
            }
            return;
          }

          if (event.data instanceof ArrayBuffer) {
            const buf = event.data;
            if (buf.byteLength < 4) return;
            const view = new DataView(buf);
            const metaLen = view.getUint32(0, false);
            if (4 + metaLen > buf.byteLength) return;
            const metaBytes = new Uint8Array(buf, 4, metaLen);
            const metaText = new TextDecoder("utf-8").decode(metaBytes);
            let meta: FrameMeta;
            try {
              meta = JSON.parse(metaText) as FrameMeta;
            } catch {
              return;
            }
            if (
              meta.type !== "frame" ||
              meta.sessionId !== activeStreamSessionIdRef.current ||
              meta.subscriptionId !== activeSubRef.current ||
              meta.tabId !== activeTabRef.current ||
              meta.pageGeneration < minPageGenRef.current ||
              meta.privacyState !== "ALLOW"
            ) {
              return;
            }
            const imgSlice = new Uint8Array(buf, 4 + metaLen);
            const blob = new Blob([imgSlice], { type: meta.mimeType || "image/jpeg" });
            const nextUrl = URL.createObjectURL(blob);
            if (objectUrlRef.current) {
              URL.revokeObjectURL(objectUrlRef.current);
            }
            objectUrlRef.current = nextUrl;
            setFrameUrl(nextUrl);
            setLastCapturedAt(meta.capturedAt);
            setFrameSeq(meta.frameSeq);
            setSafeOrigin(meta.safeOrigin);
            setObsState("LIVE");
            setStatusReason(null);
            resetStaleTimer();
          }
        };

        ws.onerror = () => {
          if (isStaleAttempt()) return;
          wipeFrame();
          clearStaleTimer();
          setObsState("DISCONNECTED");
          setStatusReason("WS_ERROR");
        };

        ws.onclose = () => {
          if (isStaleAttempt()) return;
          wipeFrame();
          clearStaleTimer();
          setObsState((prev) => (prev === "ENDED" || prev === "PRIVACY_BLOCKED" ? prev : "DISCONNECTED"));
        };
      } catch (err) {
        if (isStaleAttempt()) return;
        wipeFrame();
        clearStaleTimer();
        if (err instanceof ApiClientError && err.status === 503) {
          setObsState("UNAVAILABLE");
          setStatusReason(err.code);
        } else if (err instanceof ApiClientError && err.status === 409) {
          setObsState("ENDED");
          setStatusReason(err.code);
        } else {
          setObsState("DISCONNECTED");
          setStatusReason(err instanceof Error ? err.message : "CONNECT_FAILED");
        }
      }
    },
    [apiFetch, authenticated, clearStaleTimer, disconnectStream, resetStaleTimer, wipeFrame],
  );

  async function handleSwitchTab(nextTabId: string) {
    if (!activeSession || !subscriptionId || !apiFetch) return;
    wipeFrame();
    activeTabRef.current = nextTabId;
    setActiveTabId(nextTabId);
    setObsState("CONNECTING");
    setStatusReason("TAB_SWITCHING");
    try {
      const res = await apiFetch<{ tabId: string; safeOrigin: string | null; pageGeneration?: number }>(
        `/v1/browser/sessions/${activeSession.id}/observations/${subscriptionId}/tab`,
        {
          method: "POST",
          body: JSON.stringify({ tabId: nextTabId }),
        },
      );
      if (typeof res.pageGeneration === "number") {
        minPageGenRef.current = res.pageGeneration;
      }
      setSafeOrigin(res.safeOrigin ?? null);
      setTabs((prev) => prev.map((t) => ({ ...t, active: t.tabId === res.tabId })));
      resetStaleTimer();
    } catch (err) {
      wipeFrame();
      setObsState("DISCONNECTED");
      setStatusReason(err instanceof Error ? err.message : "TAB_SWITCH_FAILED");
    }
  }

  function handleTogglePause() {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const nextPaused = !paused;
    pausedRef.current = nextPaused;
    setPaused(nextPaused);
    ws.send(JSON.stringify({ type: nextPaused ? "pause" : "resume" }));
    if (nextPaused) {
      clearStaleTimer();
      setStatusReason("VIEWER_PAUSED");
    } else {
      setObsState("CONNECTING");
      setStatusReason(null);
      resetStaleTimer();
    }
  }

  async function handleStopObservation() {
    await disconnectStream(true);
    setObsState("ENDED");
    setStatusReason("VIEWER_CLOSED");
  }

  async function handleTakeoverClick() {
    if (!activeSession) return;
    await disconnectStream(true);
    setObsState("ENDED");
    setStatusReason("NAVIGATED_TO_TAKEOVER");
    onOpenTakeover?.(activeSession.id);
  }

  if (!taskId) {
    return null;
  }

  if (taskSessions.length === 0 || !activeSession) {
    return (
      <div className="card-subtle" data-testid="live-observe-unused">
        <h3>ブラウザライブ表示</h3>
        <p className="muted">ブラウザ未使用（このタスクに紐づく Browser セッションはありません）。</p>
      </div>
    );
  }

  const stateBadgeClass =
    obsState === "LIVE"
      ? "badge badge-ok"
      : obsState === "PRIVACY_BLOCKED" || obsState === "ENDED"
        ? "badge badge-warn"
        : "badge badge-info";

  return (
    <section
      className={expanded ? "live-observe-expanded" : "card-subtle live-observe-card"}
      aria-label="Browser Live Observation"
      data-testid="live-observe-panel"
    >
      <div className="row-between">
        <h3>
          ブラウザライブ表示 <span className="badge badge-info">READ-ONLY</span>
        </h3>
        <span className={stateBadgeClass} role="status" aria-live="polite" data-testid="live-observe-state">
          {obsState}
        </span>
      </div>

      <p className="muted">
        一時的なライブ観測です。入力・クリック・CDP操作は禁止されており、LIVE表示はタスク完了やEvidence原本を意味しません。
      </p>

      {!isOpen && capabilityStatus.checked && (
        <div className="meta-row" data-testid="live-observe-capability">
          <span>
            <strong>配信状態:</strong>{" "}
            {capabilityStatus.available ? "利用可能 (Observe-only)" : "利用不可 / 停止中"}
          </span>
          {capabilityStatus.reason && (
            <span>
              <strong>理由:</strong> {describeReason(capabilityStatus.reason)}
            </span>
          )}
        </div>
      )}

      {taskSessions.length > 1 && !preferredSessionId && (
        <label className="inline-form">
          <span>対象 Session:</span>
          <select
            aria-label="ライブ表示する Browser セッション"
            value={activeSession.id}
            onChange={(e) => {
              setSelectedSessionId(e.target.value);
              void disconnectStream(true);
              setIsOpen(false);
            }}
          >
            {taskSessions.map((s) => (
              <option key={s.id} value={s.id}>
                {s.id.slice(0, 8)} · {s.state} · mode={s.mode}
              </option>
            ))}
          </select>
        </label>
      )}

      <div className="btn-row">
        {!isOpen || obsState === "DISCONNECTED" || obsState === "ENDED" || obsState === "UNAVAILABLE" ? (
          <button
            type="button"
            disabled={!authenticated || !apiFetch}
            onClick={() => void startObservation(activeSession.id)}
            data-testid="live-observe-open-btn"
          >
            {isOpen ? "再接続" : "ブラウザをライブ表示"}
          </button>
        ) : (
          <>
            <button type="button" className="secondary-btn" onClick={handleTogglePause} data-testid="live-observe-pause-btn">
              {paused ? "再開" : "一時停止"}
            </button>
            <button
              type="button"
              className="secondary-btn"
              onClick={() => void startObservation(activeSession.id)}
              data-testid="live-observe-reconnect-btn"
            >
              再接続
            </button>
            <button
              type="button"
              className="secondary-btn"
              aria-expanded={expanded}
              onClick={() => setExpanded((v) => !v)}
              data-testid="live-observe-expand-btn"
            >
              {expanded ? "拡大を閉じる" : "拡大表示"}
            </button>
            <button
              type="button"
              className="danger-btn"
              onClick={() => void handleStopObservation()}
              data-testid="live-observe-stop-btn"
            >
              閲覧停止
            </button>
          </>
        )}

        {showTakeoverButton && onOpenTakeover && (
          <button
            type="button"
            className="secondary-btn"
            disabled={!authenticated}
            onClick={() => void handleTakeoverClick()}
            data-testid="live-observe-takeover-btn"
          >
            操作を引き継ぐ (Human Takeover)
          </button>
        )}
      </div>

      {isOpen && (
        <div className="detail-stack">
          <div className="meta-row">
            <span>
              <strong>Safe Origin:</strong> {safeOrigin ?? "(unknown)"}
            </span>
            <span>
              <strong>Tab:</strong> {activeTabId}
            </span>
            <span>
              <strong>最終フレーム:</strong> {lastCapturedAt ? new Date(lastCapturedAt).toLocaleTimeString() : "-"}
            </span>
            <span>
              <strong>Seq:</strong> {frameSeq}
            </span>
          </div>

          {tabs.length > 0 && (
            <label className="inline-form">
              <span>表示タブ:</span>
              <select
                aria-label="表示タブ選択"
                value={activeTabId}
                disabled={obsState === "ENDED" || obsState === "UNAVAILABLE"}
                onChange={(e) => void handleSwitchTab(e.target.value)}
                data-testid="live-observe-tab-select"
              >
                {tabs.map((t) => (
                  <option key={t.tabId} value={t.tabId}>
                    {t.tabId} {t.title ? `- ${t.title}` : ""} {t.safeOrigin ? `(${t.safeOrigin})` : ""}
                  </option>
                ))}
              </select>
            </label>
          )}

          {statusReason && (
            <div
              className={obsState === "PRIVACY_BLOCKED" ? "banner banner-error" : "banner"}
              role="status"
              data-testid="live-observe-reason"
            >
              状態理由: {describeReason(statusReason)}
            </div>
          )}

          <div className="live-observe-viewport" data-testid="live-observe-viewport">
            {obsState === "LIVE" && frameUrl ? (
              <img
                src={frameUrl}
                alt={`Browser live observation (${safeOrigin ?? "isolated page"})`}
                className="live-observe-img"
                data-testid="live-observe-frame-img"
              />
            ) : (
              <div className="live-observe-blank" data-testid="live-observe-blank">
                {obsState === "PRIVACY_BLOCKED"
                  ? "機密画面または感度不明のため映像を遮断しました（直前フレーム消去済み）。"
                  : obsState === "STALE"
                    ? "フレーム更新が停止したため古い画面を消去しました。"
                    : obsState === "UNAVAILABLE"
                      ? "ライブ表示は現在無効または利用不可です。"
                      : obsState === "CONNECTING"
                        ? "ライブストリームへ接続中..."
                        : "ライブストリームは停止しています。"}
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
