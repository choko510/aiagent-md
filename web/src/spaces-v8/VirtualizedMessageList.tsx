import {
  type MutableRefObject,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { UiMessageDto } from "./contracts";

export const VIRTUALIZATION_THRESHOLD = 40;
export const DEFAULT_OVERSCAN = 6;
export const MAX_COALESCED_PENDING = 32;
export const MIN_STREAM_COMMIT_INTERVAL_MS = 16;
export const MESSAGE_GAP_PX = 10;

export interface StreamDeltaItem {
  id: string;
  contentDelta: string;
  seq: number;
  role?: "user" | "assistant" | "system";
  createdAt?: string;
  uiSurface?: Record<string, unknown> | null;
}

export interface StreamQueueStats {
  maxObservedLen: number;
  totalPushed: number;
  totalCoalesced: number;
  totalEvicted: number;
  totalFlushed: number;
  commitCount: number;
  pendingCount: number;
}

/**
 * Bounded coalescing queue for high-frequency token/delta streaming updates.
 * Merges consecutive deltas targeting the same message id within a frame window
 * and bounds pending distinct message slots to `maxPending` (default 32).
 */
export class StreamCoalescingQueue {
  readonly maxPending: number;
  private readonly pending = new Map<string, StreamDeltaItem>();

  maxObservedLen = 0;
  totalPushed = 0;
  totalCoalesced = 0;
  totalEvicted = 0;
  totalFlushed = 0;
  commitCount = 0;

  constructor(maxPending: number = MAX_COALESCED_PENDING) {
    this.maxPending = Math.max(1, maxPending);
  }

  push(delta: StreamDeltaItem): void {
    this.totalPushed += 1;
    const existing = this.pending.get(delta.id);
    if (existing) {
      existing.contentDelta += delta.contentDelta;
      existing.seq = delta.seq;
      if (delta.uiSurface !== undefined) {
        existing.uiSurface = delta.uiSurface;
      }
      this.totalCoalesced += 1;
      return;
    }

    if (this.pending.size >= this.maxPending) {
      const oldestKey = this.pending.keys().next().value;
      if (oldestKey !== undefined) {
        this.pending.delete(oldestKey);
        this.totalEvicted += 1;
      }
    }

    this.pending.set(delta.id, { ...delta });
    if (this.pending.size > this.maxObservedLen) {
      this.maxObservedLen = this.pending.size;
    }
  }

  drain(): StreamDeltaItem[] {
    if (this.pending.size === 0) return [];
    const batch = Array.from(this.pending.values());
    this.pending.clear();
    this.totalFlushed += batch.length;
    this.commitCount += 1;
    return batch;
  }

  getStats(): StreamQueueStats {
    return {
      maxObservedLen: this.maxObservedLen,
      totalPushed: this.totalPushed,
      totalCoalesced: this.totalCoalesced,
      totalEvicted: this.totalEvicted,
      totalFlushed: this.totalFlushed,
      commitCount: this.commitCount,
      pendingCount: this.pending.size,
    };
  }

  reset(): void {
    this.pending.clear();
    this.maxObservedLen = 0;
    this.totalPushed = 0;
    this.totalCoalesced = 0;
    this.totalEvicted = 0;
    this.totalFlushed = 0;
    this.commitCount = 0;
  }
}

/**
 * React hook scheduling coalesced stream commits at most once per animation frame
 * and no faster than `minIntervalMs` (>= 16ms).
 */
export function useStreamCoalescingQueue(
  onCommit: (batch: readonly StreamDeltaItem[]) => void,
  options?: { maxPending?: number; minIntervalMs?: number },
) {
  const maxPending = options?.maxPending ?? MAX_COALESCED_PENDING;
  const minIntervalMs = Math.max(MIN_STREAM_COMMIT_INTERVAL_MS, options?.minIntervalMs ?? MIN_STREAM_COMMIT_INTERVAL_MS);

  const queueRef = useRef<StreamCoalescingQueue | null>(null);
  if (queueRef.current === null) {
    queueRef.current = new StreamCoalescingQueue(maxPending);
  }

  const onCommitRef = useRef(onCommit);
  onCommitRef.current = onCommit;

  const lastCommitAtRef = useRef(0);
  const rafIdRef = useRef<number | null>(null);
  const timerIdRef = useRef<number | null>(null);

  const cancelScheduled = useCallback(() => {
    if (timerIdRef.current !== null) {
      window.clearTimeout(timerIdRef.current);
      timerIdRef.current = null;
    }
    if (rafIdRef.current !== null) {
      window.cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = null;
    }
  }, []);

  const flushNow = useCallback(() => {
    cancelScheduled();
    const queue = queueRef.current;
    if (!queue) return;
    const batch = queue.drain();
    if (batch.length > 0) {
      lastCommitAtRef.current = typeof performance !== "undefined" ? performance.now() : Date.now();
      onCommitRef.current(batch);
    }
  }, [cancelScheduled]);

  const scheduleFlush = useCallback(() => {
    if (rafIdRef.current !== null || timerIdRef.current !== null) return;
    const now = typeof performance !== "undefined" ? performance.now() : Date.now();
    const elapsed = now - lastCommitAtRef.current;
    const waitMs = Math.max(0, minIntervalMs - elapsed);

    const scheduleRaf = () => {
      rafIdRef.current = window.requestAnimationFrame(() => {
        rafIdRef.current = null;
        const queue = queueRef.current;
        if (!queue) return;
        const batch = queue.drain();
        if (batch.length > 0) {
          lastCommitAtRef.current = typeof performance !== "undefined" ? performance.now() : Date.now();
          onCommitRef.current(batch);
        }
      });
    };

    if (waitMs <= 1) {
      scheduleRaf();
    } else {
      timerIdRef.current = window.setTimeout(() => {
        timerIdRef.current = null;
        scheduleRaf();
      }, waitMs);
    }
  }, [minIntervalMs]);

  const enqueue = useCallback(
    (delta: StreamDeltaItem) => {
      queueRef.current?.push(delta);
      scheduleFlush();
    },
    [scheduleFlush],
  );

  const getStats = useCallback((): StreamQueueStats => {
    return (
      queueRef.current?.getStats() ?? {
        maxObservedLen: 0,
        totalPushed: 0,
        totalCoalesced: 0,
        totalEvicted: 0,
        totalFlushed: 0,
        commitCount: 0,
        pendingCount: 0,
      }
    );
  }, []);

  const reset = useCallback(() => {
    cancelScheduled();
    queueRef.current?.reset();
    lastCommitAtRef.current = 0;
  }, [cancelScheduled]);

  useEffect(() => cancelScheduled, [cancelScheduled]);

  return useMemo(
    () => ({ enqueue, flushNow, getStats, reset }),
    [enqueue, flushNow, getStats, reset],
  );
}

/**
 * Fenwick tree (Binary Indexed Tree) maintaining variable item heights
 * for O(log N) height updates, cumulative offsets, and binary-lifted lookups.
 */
export class FenwickOffsetTree {
  private heights: Float64Array<ArrayBufferLike> = new Float64Array(0);
  private bit: Float64Array<ArrayBufferLike> = new Float64Array(1);
  private count = 0;
  private highestPow2 = 1;

  get length(): number {
    return this.count;
  }

  reset(slotHeights: Float64Array<ArrayBufferLike>): void {
    const n = slotHeights.length;
    this.count = n;
    this.heights = slotHeights;
    const bit = new Float64Array(n + 1);
    for (let i = 0; i < n; i++) {
      bit[i + 1] = slotHeights[i];
    }
    for (let i = 1; i <= n; i++) {
      const parent = i + (i & -i);
      if (parent <= n) {
        bit[parent] += bit[i];
      }
    }
    this.bit = bit;
    let pow = 1;
    while ((pow << 1) <= Math.max(1, n)) {
      pow <<= 1;
    }
    this.highestPow2 = pow;
  }

  get(index: number): number {
    if (index < 0 || index >= this.count) return 0;
    return this.heights[index];
  }

  update(index: number, newHeight: number): number {
    if (index < 0 || index >= this.count) return 0;
    const safeHeight = Math.max(24, newHeight);
    const delta = safeHeight - this.heights[index];
    if (Math.abs(delta) < 0.5) return 0;
    this.heights[index] = safeHeight;
    for (let i = index + 1; i <= this.count; i += i & -i) {
      this.bit[i] += delta;
    }
    return delta;
  }

  prefixSum(exclusiveEnd: number): number {
    const n = Math.max(0, Math.min(exclusiveEnd, this.count));
    let sum = 0;
    for (let i = n; i > 0; i -= i & -i) {
      sum += this.bit[i];
    }
    return sum;
  }

  totalHeight(): number {
    return this.prefixSum(this.count);
  }

  findIndexAtOffset(targetY: number): number {
    const n = this.count;
    if (n === 0 || targetY <= 0) return 0;
    let pos = 0;
    let acc = 0;
    for (let step = this.highestPow2; step > 0; step >>= 1) {
      const nextPos = pos + step;
      if (nextPos <= n && acc + this.bit[nextPos] <= targetY) {
        pos = nextPos;
        acc += this.bit[nextPos];
      }
    }
    return Math.min(n - 1, pos);
  }
}

export function getMessageDateKey(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

export function estimateMessageHeight(msg: UiMessageDto, showDateSeparator: boolean): number {
  const base = 96;
  const dateExtra = showDateSeparator ? 32 : 0;
  const surfaceExtra = msg.uiSurface ? 220 : 0;
  const chipsExtra = msg.taskId || (msg.artifactIds && msg.artifactIds.length > 0) ? 38 : 0;
  const hasCodeFence = msg.content.includes("```");
  const lines = msg.content.split("\n");
  let wrappedLines = 0;
  for (const line of lines) {
    wrappedLines += Math.max(1, Math.ceil(line.length / 56));
  }
  const contentExtra = Math.max(0, (wrappedLines - 1) * 21);
  const codeExtra = hasCodeFence ? 44 : 0;
  return Math.max(84, Math.min(1400, base + dateExtra + surfaceExtra + chipsExtra + contentExtra + codeExtra));
}

function messageSignature(msg: UiMessageDto, showDateSeparator: boolean): string {
  return `${msg.content.length}:${msg.uiSurface ? 1 : 0}:${msg.taskId ?? ""}:${msg.artifactIds?.length ?? 0}:${showDateSeparator ? 1 : 0}`;
}

export interface VirtualizedMessageListProps {
  messages: readonly UiMessageDto[];
  scrollContainerRef: RefObject<HTMLDivElement | null>;
  isNearBottomRef: MutableRefObject<boolean>;
  virtualizeThreshold?: number;
  overscan?: number;
  renderMessageItem: (msg: UiMessageDto, index: number, showDateSeparator: boolean) => ReactNode;
  onProgrammaticScroll?: () => void;
  onVirtualStateChange?: (info: {
    virtualized: boolean;
    startIndex: number;
    endIndex: number;
    totalCount: number;
    totalHeight: number;
  }) => void;
  onLayoutSettled?: () => void;
}

export default function VirtualizedMessageList({
  messages,
  scrollContainerRef,
  isNearBottomRef,
  virtualizeThreshold = VIRTUALIZATION_THRESHOLD,
  overscan = DEFAULT_OVERSCAN,
  renderMessageItem,
  onProgrammaticScroll,
  onVirtualStateChange,
  onLayoutSettled,
}: VirtualizedMessageListProps) {
  const totalCount = messages.length;
  const shouldVirtualize = totalCount > virtualizeThreshold;

  const listRef = useRef<HTMLDivElement | null>(null);
  const treeRef = useRef(new FenwickOffsetTree());
  const measuredMapRef = useRef<Map<string, { height: number; sig: string }>>(new Map());
  const slotElementsRef = useRef<Map<Element, { id: string; index: number; sig: string }>>(new Map());
  const resizeObserverRef = useRef<ResizeObserver | null>(null);
  const prevFirstIdRef = useRef<string | null>(null);
  const prevLastIdRef = useRef<string | null>(null);
  const prevAnchorRef = useRef<{ id: string | null; offset: number }>({ id: null, offset: 0 });
  const visibleAnchorRef = useRef<{ id: string; offsetFromContainerTop: number } | null>(null);
  const pendingExactAnchorRef = useRef<{
    id: string;
    offsetFromContainerTop: number;
    expiresAt: number;
  } | null>(null);
  const lastProgrammaticScrollTopRef = useRef<number | null>(null);
  const prevCommittedRangeRef = useRef<{ start: number; end: number }>({ start: 0, end: 0 });
  const allowInitialAnchorAdjustRef = useRef(false);

  const [range, setRange] = useState<{ start: number; end: number }>({
    start: 0,
    end: Math.min(totalCount, 40),
  });
  const [layoutVersion, setLayoutVersion] = useState(0);

  const dateMeta = useMemo(() => {
    const showDateFlags = new Uint8Array(totalCount);
    const sigs = new Array<string>(totalCount);
    let prevKey: string | null = null;
    for (let i = 0; i < totalCount; i++) {
      const m = messages[i];
      const key = getMessageDateKey(m.createdAt);
      const showDate = i === 0 || key !== prevKey;
      showDateFlags[i] = showDate ? 1 : 0;
      sigs[i] = messageSignature(m, showDate);
      prevKey = key;
    }
    return { showDateFlags, sigs };
  }, [messages, totalCount]);

  // Synchronize Fenwick height tree whenever message list changes.
  useMemo(() => {
    if (!shouldVirtualize) {
      treeRef.current.reset(new Float64Array(0));
      return;
    }
    const slotHeights = new Float64Array(totalCount);
    const activeIds = new Set<string>();
    for (let i = 0; i < totalCount; i++) {
      const msg = messages[i];
      activeIds.add(msg.id);
      const sig = dateMeta.sigs[i];
      const cached = measuredMapRef.current.get(msg.id);
      const trailingGap = i < totalCount - 1 ? MESSAGE_GAP_PX : 0;
      if (cached && cached.sig === sig) {
        slotHeights[i] = cached.height;
      } else {
        const showDate = dateMeta.showDateFlags[i] === 1;
        slotHeights[i] = estimateMessageHeight(msg, showDate) + trailingGap;
      }
    }
    if (measuredMapRef.current.size > totalCount + 256) {
      for (const key of measuredMapRef.current.keys()) {
        if (!activeIds.has(key)) {
          measuredMapRef.current.delete(key);
        }
      }
    }
    treeRef.current.reset(slotHeights);
  }, [shouldVirtualize, messages, totalCount, dateMeta]);

  const computeVisibleRange = useCallback((): { start: number; end: number } => {
    if (!shouldVirtualize || totalCount === 0) {
      return { start: 0, end: totalCount };
    }
    const scrollEl = scrollContainerRef.current;
    const listEl = listRef.current;
    const viewportH = scrollEl?.clientHeight && scrollEl.clientHeight > 0 ? scrollEl.clientHeight : 640;
    const relScrollTop =
      scrollEl && listEl
        ? Math.max(0, scrollEl.getBoundingClientRect().top - listEl.getBoundingClientRect().top)
        : (scrollEl?.scrollTop ?? 0);

    const tree = treeRef.current;
    const firstVisible = tree.findIndexAtOffset(relScrollTop);
    const lastVisible = tree.findIndexAtOffset(relScrollTop + viewportH);
    const start = Math.max(0, firstVisible - overscan);
    const end = Math.min(totalCount, lastVisible + 1 + overscan);
    return { start, end };
  }, [shouldVirtualize, totalCount, scrollContainerRef, overscan]);

  const syncVisibleRange = useCallback(() => {
    const next = computeVisibleRange();
    setRange((prev) => (prev.start === next.start && prev.end === next.end ? prev : next));
  }, [computeVisibleRange]);

  const captureVisibleAnchor = useCallback(() => {
    const scrollEl = scrollContainerRef.current;
    const listEl = listRef.current;
    if (!scrollEl || !listEl) return;
    const feedTop = scrollEl.getBoundingClientRect().top;
    const msgEls = listEl.querySelectorAll<HTMLElement>("[data-v8-msg-id]");
    let fallback: { id: string; offsetFromContainerTop: number } | null = null;
    for (const el of msgEls) {
      const id = el.getAttribute("data-v8-msg-id");
      if (!id) continue;
      const rect = el.getBoundingClientRect();
      if (rect.top >= feedTop - 1) {
        visibleAnchorRef.current = { id, offsetFromContainerTop: rect.top - feedTop };
        return;
      }
      if (!fallback && rect.bottom > feedTop + 1) {
        fallback = { id, offsetFromContainerTop: rect.top - feedTop };
      }
    }
    if (fallback) {
      visibleAnchorRef.current = fallback;
    }
  }, [scrollContainerRef]);

  const findAnchorElement = useCallback((id: string): HTMLElement | null => {
    const listEl = listRef.current;
    if (!listEl) return null;
    const msgEls = listEl.querySelectorAll<HTMLElement>("[data-v8-msg-id]");
    for (const el of msgEls) {
      if (el.getAttribute("data-v8-msg-id") === id) {
        return el;
      }
    }
    return null;
  }, []);

  useLayoutEffect(() => {
    const firstId = messages[0]?.id ?? null;
    const lastId = messages[messages.length - 1]?.id ?? null;
    const prevFirstId = prevFirstIdRef.current;
    const prevLastId = prevLastIdRef.current;
    const isPrepend =
      prevFirstId !== null &&
      prevFirstId !== firstId &&
      prevLastId === lastId &&
      !isNearBottomRef.current;

    const scrollEl = scrollContainerRef.current;
    const listEl = listRef.current;

    if (isPrepend && scrollEl) {
      const captured = visibleAnchorRef.current;
      const anchorId = captured?.id ?? prevAnchorRef.current.id ?? prevFirstId;
      const targetOffset = captured?.offsetFromContainerTop ?? 0;

      if (!shouldVirtualize) {
        const anchorEl = anchorId ? findAnchorElement(anchorId) : null;
        if (anchorEl) {
          const curOffset = anchorEl.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top;
          const diff = curOffset - targetOffset;
          if (Math.abs(diff) > 0.5) {
            onProgrammaticScroll?.();
            scrollEl.scrollTop += diff;
            lastProgrammaticScrollTopRef.current = scrollEl.scrollTop;
          }
        }
        pendingExactAnchorRef.current = null;
      } else {
        const newAnchorIdx = anchorId ? messages.findIndex((m) => m.id === anchorId) : -1;
        if (newAnchorIdx >= 0) {
          const listOffsetTop = listEl
            ? listEl.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top + scrollEl.scrollTop
            : 0;
          const desiredScrollTop = Math.max(
            0,
            listOffsetTop + treeRef.current.prefixSum(newAnchorIdx) - targetOffset,
          );
          onProgrammaticScroll?.();
          scrollEl.scrollTop = desiredScrollTop;
          lastProgrammaticScrollTopRef.current = scrollEl.scrollTop;
          pendingExactAnchorRef.current = {
            id: anchorId,
            offsetFromContainerTop: targetOffset,
            expiresAt: (typeof performance !== "undefined" ? performance.now() : Date.now()) + 500,
          };
        }
      }
      allowInitialAnchorAdjustRef.current = true;
    } else if (prevFirstId !== firstId || prevLastId !== lastId) {
      allowInitialAnchorAdjustRef.current = false;
      pendingExactAnchorRef.current = null;
    } else if (pendingExactAnchorRef.current && scrollEl) {
      const pending = pendingExactAnchorRef.current;
      const now = typeof performance !== "undefined" ? performance.now() : Date.now();
      if (now > pending.expiresAt || isNearBottomRef.current) {
        pendingExactAnchorRef.current = null;
      } else {
        const anchorEl = findAnchorElement(pending.id);
        if (anchorEl) {
          const curOffset = anchorEl.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top;
          const diff = curOffset - pending.offsetFromContainerTop;
          if (Math.abs(diff) > 0.5) {
            onProgrammaticScroll?.();
            scrollEl.scrollTop += diff;
            lastProgrammaticScrollTopRef.current = scrollEl.scrollTop;
          }
        }
      }
    }

    prevFirstIdRef.current = firstId;
    prevLastIdRef.current = lastId;
    syncVisibleRange();
    captureVisibleAnchor();
  }, [
    syncVisibleRange,
    captureVisibleAnchor,
    findAnchorElement,
    onProgrammaticScroll,
    messages,
    shouldVirtualize,
    range.start,
    range.end,
    isNearBottomRef,
    scrollContainerRef,
  ]);

  useLayoutEffect(() => {
    if (!shouldVirtualize) {
      prevAnchorRef.current = { id: null, offset: 0 };
      prevCommittedRangeRef.current = { start: 0, end: 0 };
      allowInitialAnchorAdjustRef.current = false;
      return;
    }
    const clampedStart = Math.max(0, Math.min(range.start, totalCount));
    const clampedEnd = Math.max(clampedStart, Math.min(range.end, totalCount));
    const prevRange = prevCommittedRangeRef.current;
    if (clampedStart !== prevRange.start || clampedEnd !== prevRange.end) {
      const hasOverlap = clampedStart <= prevRange.end && clampedEnd >= prevRange.start;
      // Only adjust scrollTop for newly mounted items when smoothly scrolling upward out of topSpacer.
      allowInitialAnchorAdjustRef.current = hasOverlap && clampedStart < prevRange.start;
      prevCommittedRangeRef.current = { start: clampedStart, end: clampedEnd };
    }
    prevAnchorRef.current = {
      id: messages[clampedStart]?.id ?? null,
      offset: treeRef.current.prefixSum(clampedStart),
    };
  }, [shouldVirtualize, messages, totalCount, range.start, range.end, layoutVersion]);

  useLayoutEffect(() => {
    if (layoutVersion === 0) return;
    syncVisibleRange();
    onLayoutSettled?.();
  }, [layoutVersion, syncVisibleRange, onLayoutSettled]);

  // Attach scroll + container resize listeners for anchor tracking and dynamic visible window updates.
  useEffect(() => {
    const scrollEl = scrollContainerRef.current;
    if (!scrollEl) return;

    let rafPending = false;
    const onScroll = () => {
      const expected = lastProgrammaticScrollTopRef.current;
      if (expected !== null && Math.abs(scrollEl.scrollTop - expected) <= 2) {
        lastProgrammaticScrollTopRef.current = null;
      } else {
        lastProgrammaticScrollTopRef.current = null;
        pendingExactAnchorRef.current = null;
      }
      captureVisibleAnchor();
      if (!shouldVirtualize || rafPending) return;
      rafPending = true;
      window.requestAnimationFrame(() => {
        rafPending = false;
        syncVisibleRange();
        captureVisibleAnchor();
      });
    };

    scrollEl.addEventListener("scroll", onScroll, { passive: true });
    let containerObserver: ResizeObserver | null = null;
    if (shouldVirtualize && typeof ResizeObserver !== "undefined") {
      containerObserver = new ResizeObserver(() => {
        if (rafPending) return;
        rafPending = true;
        window.requestAnimationFrame(() => {
          rafPending = false;
          syncVisibleRange();
          captureVisibleAnchor();
        });
      });
      containerObserver.observe(scrollEl);
    }

    return () => {
      scrollEl.removeEventListener("scroll", onScroll);
      containerObserver?.disconnect();
    };
  }, [shouldVirtualize, scrollContainerRef, syncVisibleRange, captureVisibleAnchor]);

  // Single ResizeObserver tracking rendered message slots and preserving scroll anchor.
  useEffect(() => {
    if (!shouldVirtualize || typeof ResizeObserver === "undefined") return;

    const ro = new ResizeObserver((entries) => {
      const scrollEl = scrollContainerRef.current;
      const listEl = listRef.current;
      const scrollRectTop = scrollEl ? scrollEl.getBoundingClientRect().top : 0;
      const listRectTop = listEl ? listEl.getBoundingClientRect().top : 0;
      const tree = treeRef.current;
      let anyUpdated = false;
      let anchorDeltaAboveViewport = 0;

      for (const entry of entries) {
        const meta = slotElementsRef.current.get(entry.target);
        if (!meta) continue;
        const boxHeight = entry.borderBoxSize?.[0]?.blockSize;
        const measured =
          typeof boxHeight === "number" && boxHeight > 0
            ? boxHeight
            : entry.target.getBoundingClientRect().height;
        if (!(measured > 0)) continue;

        const prevMeasured = measuredMapRef.current.get(meta.id);
        const wasAlreadyMeasuredSameSig = Boolean(prevMeasured && prevMeasured.sig === meta.sig);
        measuredMapRef.current.set(meta.id, { height: measured, sig: meta.sig });
        const itemViewportTop = listRectTop + tree.prefixSum(meta.index);
        const delta = tree.update(meta.index, measured);
        if (delta !== 0) {
          anyUpdated = true;
          const shouldAdjustAnchor = wasAlreadyMeasuredSameSig || allowInitialAnchorAdjustRef.current;
          if (shouldAdjustAnchor && scrollEl && !isNearBottomRef.current && itemViewportTop < scrollRectTop) {
            anchorDeltaAboveViewport += delta;
          }
        }
      }

      const pending = pendingExactAnchorRef.current;
      const now = typeof performance !== "undefined" ? performance.now() : Date.now();
      let adjustedExact = false;
      if (scrollEl && pending && now <= pending.expiresAt && !isNearBottomRef.current) {
        const anchorEl = findAnchorElement(pending.id);
        if (anchorEl) {
          const curOffset = anchorEl.getBoundingClientRect().top - scrollEl.getBoundingClientRect().top;
          const diff = curOffset - pending.offsetFromContainerTop;
          if (Math.abs(diff) > 0.5) {
            onProgrammaticScroll?.();
            scrollEl.scrollTop += diff;
            lastProgrammaticScrollTopRef.current = scrollEl.scrollTop;
          }
          adjustedExact = true;
        }
      } else if (pending && (now > pending.expiresAt || isNearBottomRef.current)) {
        pendingExactAnchorRef.current = null;
      }

      if (!adjustedExact && scrollEl && anchorDeltaAboveViewport !== 0 && !isNearBottomRef.current) {
        onProgrammaticScroll?.();
        scrollEl.scrollTop += anchorDeltaAboveViewport;
        lastProgrammaticScrollTopRef.current = scrollEl.scrollTop;
      }

      if (anyUpdated) {
        setLayoutVersion((v) => v + 1);
      }
    });

    resizeObserverRef.current = ro;
    for (const el of slotElementsRef.current.keys()) {
      ro.observe(el);
    }

    return () => {
      ro.disconnect();
      resizeObserverRef.current = null;
    };
  }, [shouldVirtualize, scrollContainerRef, isNearBottomRef, findAnchorElement, onProgrammaticScroll]);

  const bindSlotRef = useCallback(
    (id: string, index: number, sig: string) => (el: HTMLDivElement | null) => {
      // Remove any stale mapping for this index or element.
      for (const [existingEl, meta] of slotElementsRef.current.entries()) {
        if (existingEl === el) {
          slotElementsRef.current.set(existingEl, { id, index, sig });
          return;
        }
        if (meta.id === id) {
          resizeObserverRef.current?.unobserve(existingEl);
          slotElementsRef.current.delete(existingEl);
        }
      }
      if (el) {
        slotElementsRef.current.set(el, { id, index, sig });
        resizeObserverRef.current?.observe(el);
      }
    },
    [],
  );

  const safeStart = shouldVirtualize ? Math.max(0, Math.min(range.start, totalCount)) : 0;
  const safeEnd = shouldVirtualize ? Math.max(safeStart, Math.min(range.end, totalCount)) : totalCount;

  const totalHeight = shouldVirtualize ? treeRef.current.totalHeight() : 0;
  const topSpacerPx = shouldVirtualize ? treeRef.current.prefixSum(safeStart) : 0;
  const endOffsetPx = shouldVirtualize ? treeRef.current.prefixSum(safeEnd) : 0;
  const bottomSpacerPx = shouldVirtualize ? Math.max(0, totalHeight - endOffsetPx) : 0;

  useEffect(() => {
    onVirtualStateChange?.({
      virtualized: shouldVirtualize,
      startIndex: safeStart,
      endIndex: safeEnd,
      totalCount,
      totalHeight,
    });
  }, [onVirtualStateChange, shouldVirtualize, safeStart, safeEnd, totalCount, totalHeight]);

  if (!shouldVirtualize) {
    return (
      <div ref={listRef} className="v8-messages" data-testid="v8-messages">
        {messages.map((msg, idx) =>
          renderMessageItem(msg, idx, dateMeta.showDateFlags[idx] === 1),
        )}
      </div>
    );
  }

  const visibleItems: ReactNode[] = [];
  for (let idx = safeStart; idx < safeEnd; idx++) {
    const msg = messages[idx];
    const sig = dateMeta.sigs[idx];
    const showDate = dateMeta.showDateFlags[idx] === 1;
    visibleItems.push(
      <div
        key={msg.id}
        ref={bindSlotRef(msg.id, idx, sig)}
        className="v8-virt-slot"
        data-v8-virt-idx={idx}
        data-v8-virt-id={msg.id}
        style={{ paddingBottom: idx < totalCount - 1 ? MESSAGE_GAP_PX : 0 }}
      >
        {renderMessageItem(msg, idx, showDate)}
      </div>,
    );
  }

  return (
    <div
      ref={listRef}
      className="v8-messages is-virtualized"
      data-testid="v8-messages"
      data-virtualized="true"
      data-total-count={totalCount}
      style={{ gap: 0 }}
    >
      <div
        aria-hidden="true"
        data-testid="v8-virt-top-spacer"
        style={{ height: topSpacerPx, flexShrink: 0 }}
      />
      {visibleItems}
      <div
        aria-hidden="true"
        data-testid="v8-virt-bottom-spacer"
        style={{ height: bottomSpacerPx, flexShrink: 0 }}
      />
    </div>
  );
}
