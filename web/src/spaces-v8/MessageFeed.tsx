import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import SafeMarkdown from "../components/SafeMarkdown";
import SurfaceRenderer from "../ui-engine/SurfaceRenderer";
import type { MessageFeedProps } from "./componentContracts";
import type { UiMessageDto, UiProposalDto } from "./contracts";
import VirtualizedMessageList, {
  type StreamDeltaItem,
  type StreamQueueStats,
  useStreamCoalescingQueue,
} from "./VirtualizedMessageList";

export interface V8FeedBenchApi {
  loadSyntheticMessages: (count: number, opts?: { scrollTo?: "top" | "bottom" }) => void;
  prependSyntheticMessages: (count: number) => void;
  clearSyntheticMessages: () => void;
  pushStreamDelta: (delta: StreamDeltaItem) => void;
  flushStreamNow: () => void;
  getStreamStats: () => StreamQueueStats;
  resetStreamStats: () => void;
  startStreamBench: (opts?: {
    rateHz?: number;
    durationMs?: number;
    distinctMessages?: number;
  }) => Promise<{
    elapsedMs: number;
    frameDeltasMs: number[];
    droppedFrames: number;
    stats: StreamQueueStats;
    commitsPerSec: number;
  }>;
  getFeedState: () => {
    totalCount: number;
    renderedDomCount: number;
    scrollTop: number;
    scrollHeight: number;
    clientHeight: number;
    virtualized: boolean;
    startIndex: number;
    endIndex: number;
    totalHeight: number;
  };
}

declare global {
  interface Window {
    __v8FeedBench?: V8FeedBenchApi;
  }
}

const SYNTHETIC_VARIANTS = [
  "了解しました。次の手順で確認を進めます。",
  "## 実行計画サマリー\n- Gateway 経由の認可確認\n- Sentinel ポリシー評価\n- Artifact 保存と通知",
  "テスト結果の抜粋です。\n```python\ndef check_boundary(tenant_id: str) -> bool:\n    return bool(tenant_id)\n```\n問題なく通過しました。",
  "長文メッセージ検証: 仮想スクロール環境下でも日本語文字幅の折り返しやツールバー配置、日付セパレータの境界、および ResizeObserver による実測高さキャッシュが滑らかに追従することを確認します。",
  "承知しました。Workspace の変更点を右パネルの「実行詳細」と「成果物」に記録しました。",
];

function buildSyntheticMessages(count: number, prefix = "synth", baseTimeMs = Date.UTC(2026, 11, 1, 9, 0, 0)): UiMessageDto[] {
  const out = new Array<UiMessageDto>(count);
  for (let i = 0; i < count; i++) {
    const dayOffset = Math.floor(i / 250);
    const createdAt = new Date(baseTimeMs + dayOffset * 86_400_000 + (i % 250) * 15_000).toISOString();
    const variant = SYNTHETIC_VARIANTS[i % SYNTHETIC_VARIANTS.length];
    out[i] = {
      id: `${prefix}-${i}`,
      spaceId: "space-bench",
      channelId: "ch-bench",
      threadId: null,
      role: i % 2 === 0 ? "user" : "assistant",
      content: `[#${i + 1}] ${variant}`,
      taskId: null,
      runId: null,
      artifactIds: [],
      uiSurface: null,
      proposalId: null,
      idempotencyKey: null,
      createdAt,
    };
  }
  return out;
}

function extractCodeBlocks(text: string): string[] {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: string[] = [];
  let i = 0;
  while (i < lines.length && blocks.length < 32) {
    if (lines[i].trimStart().startsWith("```")) {
      const buf: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trimStart().startsWith("```")) {
        buf.push(lines[i]);
        i += 1;
      }
      blocks.push(buf.join("\n"));
    }
    i += 1;
  }
  return blocks;
}

function formatDateLabel(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString("ja-JP", {
    year: "numeric",
    month: "long",
    day: "numeric",
    weekday: "short",
  });
}

function formatTimeLabel(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" });
}

function proposalDescription(proposal: UiProposalDto): string | null {
  const raw = proposal.payload?.description ?? proposal.payload?.summary;
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
}

function proposalSuggestedChannels(proposal: UiProposalDto): string[] {
  const raw = proposal.payload?.channels;
  if (!Array.isArray(raw)) return [];
  return raw
    .map((item) => (typeof item === "string" ? item.trim() : ""))
    .filter(Boolean)
    .slice(0, 12);
}

async function copyTextSafely(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fallback below
    }
  }
  if (typeof document !== "undefined") {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "true");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch {
      return false;
    }
  }
  return false;
}

export default function MessageFeed({
  scopeKey,
  mode,
  title,
  messages,
  loading,
  hasMoreOlder = false,
  loadingOlder = false,
  onLoadOlder,
  proposals,
  onBranchThread,
  onBranchChannel,
  onSaveToNote,
  onProposeSpace,
  onAcceptProposal,
  onDismissProposal,
  onActionIntent,
  onOpenArtifact,
  onOpenTaskExecution,
}: MessageFeedProps) {
  const feedRef = useRef<HTMLDivElement | null>(null);
  const isNearBottomRef = useRef(true);
  const prevScopeKeyRef = useRef<string | undefined>(scopeKey);
  const prevScrollHeightRef = useRef(0);
  const prevFirstIdRef = useRef<string | null>(null);
  const prevLastIdRef = useRef<string | null>(null);
  const prevLastContentLenRef = useRef(0);
  const prevLenRef = useRef(0);
  const prevMessagesIdentityRef = useRef<readonly UiMessageDto[] | null>(null);
  const pendingScrollTargetRef = useRef<"auto" | "top" | "bottom">("auto");
  const programmaticScrollTargetRef = useRef<number | null>(null);
  const programmaticNearBottomRef = useRef<boolean | null>(null);
  const jumpingToBottomRef = useRef(false);
  const jumpTimerRef = useRef<number | null>(null);
  const virtStateRef = useRef({
    virtualized: false,
    startIndex: 0,
    endIndex: 0,
    totalCount: 0,
    totalHeight: 0,
  });

  const [overrideMessages, setOverrideMessages] = useState<UiMessageDto[] | null>(null);
  const baseMessagesRef = useRef(messages);
  baseMessagesRef.current = messages;

  const [showJumpButton, setShowJumpButton] = useState(false);
  const [copiedCodeKey, setCopiedCodeKey] = useState<string | null>(null);
  const [copyErrorKey, setCopyErrorKey] = useState<string | null>(null);
  const [busyProposals, setBusyProposals] = useState<Record<string, boolean>>({});
  const [proposalErrors, setProposalErrors] = useState<Record<string, string>>({});
  const copyTimerRef = useRef<number | null>(null);
  const streamTimerRef = useRef<number | null>(null);

  const effectiveMessages = overrideMessages ?? messages;

  // Reset synthetic bench override when underlying server messages change.
  useEffect(() => {
    setOverrideMessages(null);
  }, [messages]);

  const handleStreamBatchCommit = useCallback((batch: readonly StreamDeltaItem[]) => {
    if (batch.length === 0) return;
    setOverrideMessages((prev) => {
      const source = prev ?? baseMessagesRef.current;
      const next = source.slice();
      const indexById = new Map<string, number>();
      // Build fast index lookup on tail window first, then fallback if needed.
      const tailStart = Math.max(0, next.length - 64);
      for (let i = tailStart; i < next.length; i++) {
        indexById.set(next[i].id, i);
      }
      for (const delta of batch) {
        let idx = indexById.get(delta.id);
        if (idx === undefined && tailStart > 0) {
          idx = next.findIndex((m) => m.id === delta.id);
        }
        if (idx !== undefined && idx >= 0) {
          const cur = next[idx];
          next[idx] = {
            ...cur,
            content: cur.content + delta.contentDelta,
            uiSurface: delta.uiSurface !== undefined ? delta.uiSurface : cur.uiSurface,
          };
        } else {
          const created: UiMessageDto = {
            id: delta.id,
            spaceId: source[0]?.spaceId ?? "space-stream",
            channelId: source[0]?.channelId ?? "ch-stream",
            threadId: null,
            role: delta.role ?? "assistant",
            content: delta.contentDelta,
            taskId: null,
            runId: null,
            artifactIds: [],
            uiSurface: delta.uiSurface ?? null,
            proposalId: null,
            idempotencyKey: null,
            createdAt: delta.createdAt ?? new Date().toISOString(),
          };
          indexById.set(created.id, next.length);
          next.push(created);
        }
      }
      return next;
    });
  }, []);

  const streamQueue = useStreamCoalescingQueue(handleStreamBatchCommit, {
    maxPending: 32,
    minIntervalMs: 16,
  });

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
      if (streamTimerRef.current !== null) {
        window.clearInterval(streamTimerRef.current);
      }
      if (jumpTimerRef.current !== null) {
        window.clearTimeout(jumpTimerRef.current);
      }
    };
  }, []);

  // Expose deterministic bench/debug harness ONLY in dev mode or when ?v8Bench=1 is set.
  useEffect(() => {
    const benchEnabled =
      import.meta.env.DEV ||
      (typeof window !== "undefined" &&
        new URLSearchParams(window.location.search).get("v8Bench") === "1");
    if (!benchEnabled) {
      if (typeof window !== "undefined" && "__v8FeedBench" in window) {
        delete window.__v8FeedBench;
      }
      return;
    }

    const api: V8FeedBenchApi = {
      loadSyntheticMessages: (count, opts) => {
        const clamped = Math.max(0, Math.min(50_000, Math.floor(count)));
        pendingScrollTargetRef.current = opts?.scrollTo ?? "bottom";
        setOverrideMessages(buildSyntheticMessages(clamped));
      },
      prependSyntheticMessages: (count) => {
        const clamped = Math.max(1, Math.min(5_000, Math.floor(count)));
        setOverrideMessages((prev) => {
          const cur = prev ?? baseMessagesRef.current;
          const oldestMs = cur[0] ? Date.parse(cur[0].createdAt) : Date.UTC(2026, 11, 1, 9, 0, 0);
          const safeBase = Number.isNaN(oldestMs) ? Date.UTC(2026, 11, 1, 9, 0, 0) : oldestMs - clamped * 20_000;
          const prefixItems = buildSyntheticMessages(clamped, `pre-${Date.now()}`, safeBase);
          return [...prefixItems, ...cur];
        });
      },
      clearSyntheticMessages: () => {
        pendingScrollTargetRef.current = "auto";
        setOverrideMessages(null);
      },
      pushStreamDelta: (delta) => {
        streamQueue.enqueue(delta);
      },
      flushStreamNow: () => {
        streamQueue.flushNow();
      },
      getStreamStats: () => streamQueue.getStats(),
      resetStreamStats: () => streamQueue.reset(),
      startStreamBench: (opts) => {
        if (streamTimerRef.current !== null) {
          window.clearInterval(streamTimerRef.current);
          streamTimerRef.current = null;
        }
        streamQueue.reset();
        const rateHz = Math.max(50, Math.min(240, opts?.rateHz ?? 55));
        const durationMs = Math.max(500, Math.min(10_000, opts?.durationMs ?? 2000));
        const distinctMessages = Math.max(1, Math.min(8, opts?.distinctMessages ?? 1));
        const intervalMs = Math.max(5, Math.floor(1000 / rateHz));
        const streamRunId = `stream-bench-${Date.now()}`;
        const tokens = [
          "トークン更新 ",
          "日本語CJK描画 ",
          "`coalesce<=32` ",
          "rAF-bounded ",
          "scroll-anchor ",
          "安全境界検証。\n",
        ];

        return new Promise((resolve) => {
          const startAt = performance.now();
          let seq = 1;
          const frameDeltasMs: number[] = [];
          let lastFrameAt = startAt;
          let rafHandle = 0;
          let stopped = false;

          streamQueue.enqueue({
            id: `${streamRunId}-0`,
            contentDelta: "## 高頻度ストリーミング計測\n",
            seq: seq++,
            role: "assistant",
          });

          const tickFrame = (now: number) => {
            if (stopped) return;
            frameDeltasMs.push(now - lastFrameAt);
            lastFrameAt = now;
            if (now - startAt < durationMs) {
              rafHandle = window.requestAnimationFrame(tickFrame);
            }
          };
          rafHandle = window.requestAnimationFrame(tickFrame);

          streamTimerRef.current = window.setInterval(() => {
            const elapsed = performance.now() - startAt;
            if (elapsed >= durationMs) {
              if (streamTimerRef.current !== null) {
                window.clearInterval(streamTimerRef.current);
                streamTimerRef.current = null;
              }
              stopped = true;
              window.cancelAnimationFrame(rafHandle);
              streamQueue.flushNow();
              const stats = streamQueue.getStats();
              const totalElapsed = Math.max(1, performance.now() - startAt);
              const droppedFrames = frameDeltasMs.filter((dt) => dt > 33.4).length;
              resolve({
                elapsedMs: totalElapsed,
                frameDeltasMs,
                droppedFrames,
                stats,
                commitsPerSec: (stats.commitCount * 1000) / totalElapsed,
              });
              return;
            }
            const targetIdx = seq % distinctMessages;
            streamQueue.enqueue({
              id: `${streamRunId}-${targetIdx}`,
              contentDelta: tokens[seq % tokens.length],
              seq: seq++,
              role: "assistant",
            });
          }, intervalMs);
        });
      },
      getFeedState: () => {
        const el = feedRef.current;
        const v = virtStateRef.current;
        const renderedDomCount = el ? el.querySelectorAll(".v8-msg").length : 0;
        return {
          totalCount: v.totalCount,
          renderedDomCount,
          scrollTop: el?.scrollTop ?? 0,
          scrollHeight: el?.scrollHeight ?? 0,
          clientHeight: el?.clientHeight ?? 0,
          virtualized: v.virtualized,
          startIndex: v.startIndex,
          endIndex: v.endIndex,
          totalHeight: v.totalHeight,
        };
      },
    };

    window.__v8FeedBench = api;
    return () => {
      if (window.__v8FeedBench === api) {
        delete window.__v8FeedBench;
      }
    };
  }, [streamQueue]);

  const handleProgrammaticScroll = useCallback(() => {
    const el = feedRef.current;
    if (el) {
      programmaticScrollTargetRef.current = el.scrollTop;
      programmaticNearBottomRef.current = isNearBottomRef.current;
    }
  }, []);

  useLayoutEffect(() => {
    const el = feedRef.current;
    const scopeChanged = prevScopeKeyRef.current !== scopeKey;
    if (scopeChanged) {
      prevScopeKeyRef.current = scopeKey;
      prevLenRef.current = 0;
      isNearBottomRef.current = true;
      jumpingToBottomRef.current = false;
    }

    const firstId = effectiveMessages[0]?.id ?? null;
    const lastMsg = effectiveMessages[effectiveMessages.length - 1];
    const lastId = lastMsg?.id ?? null;
    const lastContentLen = lastMsg?.content.length ?? 0;

    if (!el) {
      prevFirstIdRef.current = firstId;
      prevLastIdRef.current = lastId;
      prevLastContentLenRef.current = lastContentLen;
      prevLenRef.current = effectiveMessages.length;
      return;
    }

    const explicitTarget = pendingScrollTargetRef.current;
    pendingScrollTargetRef.current = "auto";

    const switchedScope =
      scopeChanged ||
      (prevLenRef.current > 0 &&
        effectiveMessages.length > 0 &&
        prevFirstIdRef.current !== firstId &&
        prevLastIdRef.current !== lastId);

    const isPrepend =
      prevLenRef.current > 0 &&
      prevFirstIdRef.current !== firstId &&
      prevLastIdRef.current === lastId &&
      !isNearBottomRef.current;

    if (effectiveMessages.length === 0) {
      isNearBottomRef.current = true;
      setShowJumpButton(false);
    } else if (explicitTarget === "top") {
      el.scrollTop = 0;
      programmaticScrollTargetRef.current = el.scrollTop;
      isNearBottomRef.current = el.scrollHeight <= el.clientHeight + 64;
      programmaticNearBottomRef.current = isNearBottomRef.current;
      setShowJumpButton(!isNearBottomRef.current);
    } else if (explicitTarget === "bottom" || prevLenRef.current === 0 || switchedScope) {
      el.scrollTop = el.scrollHeight;
      programmaticScrollTargetRef.current = el.scrollTop;
      isNearBottomRef.current = true;
      programmaticNearBottomRef.current = true;
      setShowJumpButton(false);
    } else if (isPrepend) {
      // Anchor preservation is handled by VirtualizedMessageList across both
      // non-virtualized and virtualized modes (including threshold crossings).
      setShowJumpButton(true);
    } else if (
      effectiveMessages.length !== prevLenRef.current ||
      prevLastIdRef.current !== lastId ||
      prevLastContentLenRef.current !== lastContentLen
    ) {
      if (isNearBottomRef.current) {
        el.scrollTop = el.scrollHeight;
        programmaticScrollTargetRef.current = el.scrollTop;
        programmaticNearBottomRef.current = true;
        setShowJumpButton(false);
      } else {
        setShowJumpButton(true);
      }
    }

    prevScrollHeightRef.current = el.scrollHeight;
    prevFirstIdRef.current = firstId;
    prevLastIdRef.current = lastId;
    prevLastContentLenRef.current = lastContentLen;
    prevLenRef.current = effectiveMessages.length;
    prevMessagesIdentityRef.current = effectiveMessages;
  }, [effectiveMessages, scopeKey, title]);

  const handleScroll = () => {
    const el = feedRef.current;
    if (!el) return;
    prevScrollHeightRef.current = el.scrollHeight;

    const progTarget = programmaticScrollTargetRef.current;
    const progNearBottom = programmaticNearBottomRef.current;
    programmaticScrollTargetRef.current = null;
    programmaticNearBottomRef.current = null;
    if (progTarget !== null && Math.abs(el.scrollTop - progTarget) <= 2) {
      if (progNearBottom) {
        const beforeTop = el.scrollTop;
        el.scrollTop = el.scrollHeight;
        if (Math.abs(el.scrollTop - beforeTop) > 1) {
          programmaticScrollTargetRef.current = el.scrollTop;
          programmaticNearBottomRef.current = true;
        }
        isNearBottomRef.current = true;
        setShowJumpButton(false);
      }
      return;
    }

    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = distFromBottom <= 64;
    isNearBottomRef.current = nearBottom;
    if (nearBottom && jumpingToBottomRef.current) {
      jumpingToBottomRef.current = false;
      if (jumpTimerRef.current !== null) {
        window.clearTimeout(jumpTimerRef.current);
        jumpTimerRef.current = null;
      }
    }
    setShowJumpButton(!nearBottom && effectiveMessages.length > 0);

    if (
      hasMoreOlder &&
      !loadingOlder &&
      onLoadOlder &&
      !nearBottom &&
      !jumpingToBottomRef.current &&
      el.scrollHeight > el.clientHeight + 120 &&
      el.scrollTop <= 120
    ) {
      onLoadOlder();
    }
  };

  const scrollToLatest = () => {
    const el = feedRef.current;
    if (!el) return;
    jumpingToBottomRef.current = true;
    if (jumpTimerRef.current !== null) {
      window.clearTimeout(jumpTimerRef.current);
    }
    jumpTimerRef.current = window.setTimeout(() => {
      jumpingToBottomRef.current = false;
      jumpTimerRef.current = null;
    }, 800);
    const reduceMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    el.scrollTo({
      top: el.scrollHeight,
      behavior: reduceMotion ? "auto" : "smooth",
    });
    isNearBottomRef.current = true;
    setShowJumpButton(false);
  };

  const handleCopyCode = async (key: string, code: string) => {
    const ok = await copyTextSafely(code);
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    if (ok) {
      setCopyErrorKey(null);
      setCopiedCodeKey(key);
    } else {
      setCopiedCodeKey(null);
      setCopyErrorKey(key);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedCodeKey(null);
      setCopyErrorKey(null);
    }, 2200);
  };

  const handleProposalAction = async (
    proposalId: string,
    kind: "accept" | "dismiss",
  ) => {
    if (busyProposals[proposalId]) return;
    setBusyProposals((prev) => ({ ...prev, [proposalId]: true }));
    setProposalErrors((prev) => {
      const next = { ...prev };
      delete next[proposalId];
      return next;
    });
    try {
      if (kind === "accept") {
        await onAcceptProposal(proposalId);
      } else {
        await onDismissProposal(proposalId);
      }
    } catch (err) {
      setProposalErrors((prev) => ({
        ...prev,
        [proposalId]: err instanceof Error ? err.message : "提案の処理に失敗しました",
      }));
    } finally {
      setBusyProposals((prev) => ({ ...prev, [proposalId]: false }));
    }
  };

  const codeBlocksByMsgId = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const msg of effectiveMessages) {
      if (msg.content.includes("```")) {
        const blocks = extractCodeBlocks(msg.content);
        if (blocks.length > 0) map.set(msg.id, blocks);
      }
    }
    return map;
  }, [effectiveMessages]);

  const handleVirtualStateChange = useCallback(
    (info: {
      virtualized: boolean;
      startIndex: number;
      endIndex: number;
      totalCount: number;
      totalHeight: number;
    }) => {
      virtStateRef.current = info;
    },
    [],
  );

  const effectiveMessagesRef = useRef(effectiveMessages);
  effectiveMessagesRef.current = effectiveMessages;

  const handleLayoutSettled = useCallback(() => {
    const el = feedRef.current;
    if (el && prevMessagesIdentityRef.current === effectiveMessagesRef.current) {
      if (isNearBottomRef.current) {
        el.scrollTop = el.scrollHeight;
        programmaticScrollTargetRef.current = el.scrollTop;
        programmaticNearBottomRef.current = true;
        setShowJumpButton(false);
      }
      prevScrollHeightRef.current = el.scrollHeight;
    }
  }, []);

  const renderMessageCard = (msg: UiMessageDto, _idx: number, showDateSeparator: boolean) => {
    const isAssistant = msg.role === "assistant";
    const isSystem = msg.role === "system";
    const isStreaming = msg.deliveryStatus === "streaming";
    const isFailed = msg.deliveryStatus === "failed";
    const authorName = isAssistant ? "AI" : isSystem ? "システム" : "あなた";
    const avatarGlyph = isAssistant ? "AI" : isSystem ? "SYS" : "あ";
    const codeBlocks = codeBlocksByMsgId.get(msg.id) ?? [];

    return (
      <Fragment key={msg.id}>
        {showDateSeparator && (
          <div
            className="v8-date-separator"
            role="separator"
            data-testid="v8-date-separator"
          >
            <span>{formatDateLabel(msg.createdAt)}</span>
          </div>
        )}

        <article
          className={`v8-msg ${isAssistant ? "is-assistant" : isSystem ? "is-system" : "is-user"}`}
          data-testid={`v8-msg-${msg.id}`}
          data-v8-msg-id={msg.id}
        >
          <div
            className={`v8-avatar ${isAssistant ? "ai" : isSystem ? "system" : ""}`}
            aria-hidden="true"
          >
            {avatarGlyph}
          </div>

          <div className="v8-msg-body">
            <div className="v8-msg-head-row">
              <div className="v8-msg-author">
                <span>{authorName}</span>
                {isAssistant && <span className="v8-bot-tag">APP</span>}
                {isStreaming && (
                  <span className="v8-ir-badge v8-ir-badge-info" data-testid={`v8-msg-streaming-${msg.id}`}>
                    生成中...
                  </span>
                )}
                {isFailed && (
                  <span className="v8-ir-badge v8-ir-badge-warn" data-testid={`v8-msg-failed-${msg.id}`}>
                    失敗
                  </span>
                )}
                <time dateTime={msg.createdAt}>{formatTimeLabel(msg.createdAt)}</time>
              </div>

              <div
                className="v8-msg-toolbar"
                role="toolbar"
                aria-label="メッセージ操作"
                data-testid={`v8-msg-toolbar-${msg.id}`}
              >
                <button
                  type="button"
                  className="v8-msg-action-btn"
                  data-testid={`v8-msg-branch-thread-${msg.id}`}
                  onClick={() => onBranchThread(msg)}
                >
                  スレッド分岐
                </button>
                {onBranchChannel && (
                  <button
                    type="button"
                    className="v8-msg-action-btn"
                    data-testid={`v8-msg-branch-channel-${msg.id}`}
                    onClick={() => onBranchChannel(msg)}
                  >
                    チャンネル分岐
                  </button>
                )}
                <button
                  type="button"
                  className="v8-msg-action-btn"
                  data-testid={`v8-msg-save-note-${msg.id}`}
                  onClick={() => onSaveToNote(msg)}
                >
                  メモへ保存
                </button>
                {onProposeSpace && (
                  <button
                    type="button"
                    className="v8-msg-action-btn"
                    data-testid={`v8-msg-propose-space-${msg.id}`}
                    onClick={() => onProposeSpace(msg)}
                  >
                    スペース整理提案
                  </button>
                )}
              </div>
            </div>

            <SafeMarkdown text={msg.content || (isStreaming ? "思考中..." : "")} testId={`v8-msg-md-${msg.id}`} />

            {codeBlocks.length > 0 && (
              <div className="v8-msg-code-actions" data-testid={`v8-msg-code-actions-${msg.id}`}>
                {codeBlocks.map((code, cIdx) => {
                  const key = `${msg.id}:${cIdx}`;
                  const copied = copiedCodeKey === key;
                  const failed = copyErrorKey === key;
                  return (
                    <button
                      key={key}
                      type="button"
                      className={`v8-code-copy-btn ${copied ? "copied" : ""}`}
                      data-testid={`v8-copy-code-${msg.id}-${cIdx}`}
                      onClick={() => void handleCopyCode(key, code)}
                    >
                      {copied
                        ? "コピーしました ✓"
                        : failed
                          ? "コピー失敗"
                          : codeBlocks.length === 1
                            ? "コードをコピー"
                            : `コード #${cIdx + 1} をコピー`}
                    </button>
                  );
                })}
              </div>
            )}

            {(msg.taskId || (msg.artifactIds && msg.artifactIds.length > 0)) && (
              <div className="v8-msg-chips">
                {msg.taskId && (
                  <button
                    type="button"
                    className="v8-task-badge"
                    data-testid={`v8-msg-task-${msg.taskId}`}
                    onClick={() => onOpenTaskExecution(msg.taskId!)}
                  >
                    ⚙ 実行詳細: {msg.taskId.slice(0, 8)}
                  </button>
                )}
                {msg.artifactIds?.map((artId) => (
                  <button
                    key={artId}
                    type="button"
                    className="v8-artifact-pill"
                    data-testid={`v8-msg-artifact-${artId}`}
                    onClick={() => onOpenArtifact(artId)}
                  >
                    📎 Artifact: {artId.slice(0, 8)}
                  </button>
                ))}
              </div>
            )}

            {msg.uiSurface && (
              <div
                className="v8-msg-surface"
                data-testid={`v8-msg-surface-${msg.id}`}
              >
                <SurfaceRenderer
                  rawSurface={msg.uiSurface}
                  onActionIntent={onActionIntent}
                  testId={`v8-surface-msg-${msg.id}`}
                />
              </div>
            )}
          </div>
        </article>
      </Fragment>
    );
  };

  return (
    <div className="v8-feed-container">
      <div
        ref={feedRef}
        className="v8-feed"
        data-testid="v8-feed"
        onScroll={handleScroll}
      >
        <div className="v8-feed-inner v8-feed-inner-800">
          {loading && (
            <div className="v8-feed-loading" role="status" data-testid="v8-feed-loading">
              メッセージを読み込み中...
            </div>
          )}

          {mode === "home_empty" && effectiveMessages.length === 0 && !loading && (
            <section className="v8-welcome-hero" data-testid="v8-welcome-hero">
              <h1>新しい会話を始める</h1>
              <p className="v8-welcome-sub">
                1話題 = 1チャット でシンプルに整理できます。会話が育ったらメッセージからスレッド分岐・チャンネル分岐・スペース整理提案へ進められます。
              </p>
            </section>
          )}

          {mode !== "home_empty" && effectiveMessages.length === 0 && !loading && (
            <div className="v8-empty-state" data-testid="v8-feed-empty">
              {title} にまだメッセージはありません。下の入力欄から送信できます。
            </div>
          )}

          {hasMoreOlder && effectiveMessages.length > 0 && !loading && (
            <div className="v8-load-older-bar">
              <button
                type="button"
                className="v8-pill-btn v8-load-older-btn"
                data-testid="v8-load-older-messages"
                disabled={loadingOlder}
                onClick={() => onLoadOlder?.()}
              >
                {loadingOlder ? "過去のメッセージを読み込み中..." : "過去のメッセージを読み込む"}
              </button>
            </div>
          )}

          {effectiveMessages.length > 0 && (
            <VirtualizedMessageList
              messages={effectiveMessages}
              scrollContainerRef={feedRef}
              isNearBottomRef={isNearBottomRef}
              renderMessageItem={renderMessageCard}
              onProgrammaticScroll={handleProgrammaticScroll}
              onVirtualStateChange={handleVirtualStateChange}
              onLayoutSettled={handleLayoutSettled}
            />
          )}

          {proposals.length > 0 && (
            <section
              className="v8-proposals"
              aria-label="スペース整理提案"
              data-testid="v8-proposals"
            >
              {proposals.map((proposal) => {
                const isBusy = Boolean(busyProposals[proposal.id]);
                const isPending = proposal.status === "pending";
                const desc = proposalDescription(proposal);
                const suggestedChannels = proposalSuggestedChannels(proposal);
                const errText = proposalErrors[proposal.id];

                return (
                  <div
                    key={proposal.id}
                    className={`v8-proposal-card status-${proposal.status}`}
                    data-testid={`v8-proposal-${proposal.id}`}
                  >
                    <div className="v8-proposal-head">
                      <strong>{proposal.title}</strong>
                      <span
                        className={`v8-ir-badge ${
                          proposal.status === "accepted"
                            ? "v8-ir-badge-success"
                            : proposal.status === "dismissed"
                              ? "v8-ir-badge-neutral"
                              : "v8-ir-badge-info"
                        }`}
                        data-testid={`v8-proposal-status-${proposal.id}`}
                      >
                        {proposal.status === "accepted"
                          ? "accepted (作成済み)"
                          : proposal.status === "dismissed"
                            ? "dismissed (見送り)"
                            : "pending (提案中)"}
                      </span>
                    </div>

                    {desc && <p className="v8-proposal-desc">{desc}</p>}

                    {suggestedChannels.length > 0 && (
                      <div className="v8-proposal-channels">
                        {suggestedChannels.map((chName) => (
                          <span key={chName} className="v8-proposal-ch-chip">
                            # {chName}
                          </span>
                        ))}
                      </div>
                    )}

                    {errText && (
                      <div className="v8-inline-error" role="alert">
                        {errText}
                      </div>
                    )}

                    <div className="v8-proposal-actions">
                      <button
                        type="button"
                        className="v8-send-btn"
                        disabled={isBusy || !isPending}
                        data-testid={`v8-proposal-accept-${proposal.id}`}
                        onClick={() => void handleProposalAction(proposal.id, "accept")}
                      >
                        {isBusy
                          ? "処理中..."
                          : proposal.status === "accepted"
                            ? "承認済み"
                            : "スペースを作成"}
                      </button>
                      <button
                        type="button"
                        className="v8-pill-btn"
                        disabled={isBusy || !isPending}
                        data-testid={`v8-proposal-dismiss-${proposal.id}`}
                        onClick={() => void handleProposalAction(proposal.id, "dismiss")}
                      >
                        {proposal.status === "dismissed" ? "見送り済み" : "見送る"}
                      </button>
                    </div>
                  </div>
                );
              })}
            </section>
          )}
        </div>
      </div>

      {showJumpButton && (
        <button
          type="button"
          className="v8-jump-latest-btn"
          data-testid="v8-jump-latest"
          onClick={scrollToLatest}
        >
          ↓ 最新へ
        </button>
      )}
    </div>
  );
}
