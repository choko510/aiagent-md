import { ChatMessage } from './fixture';

export interface StreamDelta {
  messageId: string;
  textDelta: string;
  seq: number;
}

export const MAX_STREAM_QUEUE_LEN = 32;

export class CoalescedStreamQueue {
  private items: StreamDelta[] = [];
  public maxObservedLen = 0;
  public totalPushed = 0;
  public totalCoalesced = 0;
  public totalEvicted = 0;

  push(delta: StreamDelta) {
    this.totalPushed++;
    const existing = this.items.find((x) => x.messageId === delta.messageId);
    if (existing) {
      existing.textDelta += delta.textDelta;
      existing.seq = delta.seq;
      this.totalCoalesced++;
      return;
    }
    if (this.items.length >= MAX_STREAM_QUEUE_LEN) {
      this.items.shift();
      this.totalEvicted++;
    }
    this.items.push(delta);
    if (this.items.length > this.maxObservedLen) {
      this.maxObservedLen = this.items.length;
    }
  }

  drainAll(): StreamDelta[] {
    const out = this.items.slice();
    this.items.length = 0;
    return out;
  }

  get length(): number {
    return this.items.length;
  }
}

export function estimateHeight(msg: ChatMessage, contentWidth: number): number {
  const w = Math.max(180, contentWidth - 76);
  const charsPerLine = Math.max(14, w / 11.5);
  let lines = 0;
  let inCode = false;
  let tableRows = 0;
  for (const raw of msg.text.split('\n')) {
    const t = raw.trim();
    if (t.startsWith('```')) {
      inCode = !inCode;
      lines += 1.2;
      continue;
    }
    if (t.startsWith('|')) {
      tableRows++;
      continue;
    }
    if (inCode) {
      lines += 1;
    } else if (t.startsWith('#')) {
      lines += 1.6;
    } else {
      lines += Math.max(1, Math.ceil((raw.length * 1.1) / charsPerLine));
    }
  }
  if (lines === 0 && tableRows === 0) lines = 1;
  const tableH = tableRows > 0 ? tableRows * 26 + 12 : 0;
  return Math.max(58, 52 + lines * 22 + tableH);
}

export class MessageVirtualizer {
  private heights: number[] = [];
  private measured: boolean[] = [];
  private revisions: number[] = [];
  public offsets: number[] = [0];
  private spacing = 8;

  sync(messages: ChatMessage[], width: number) {
    let dirty = false;
    if (this.heights.length !== messages.length) {
      const oldLen = this.heights.length;
      this.heights.length = messages.length;
      this.measured.length = messages.length;
      this.revisions.length = messages.length;
      for (let i = oldLen; i < messages.length; i++) {
        this.heights[i] = estimateHeight(messages[i], width);
        this.measured[i] = false;
        this.revisions[i] = messages[i].revision;
      }
      dirty = true;
    }
    for (let i = 0; i < messages.length; i++) {
      if (this.revisions[i] !== messages[i].revision) {
        this.heights[i] = estimateHeight(messages[i], width);
        this.measured[i] = false;
        this.revisions[i] = messages[i].revision;
        dirty = true;
      }
    }
    if (dirty) this.rebuild();
  }

  recordMeasured(index: number, h: number) {
    if (index < 0 || index >= this.heights.length) return;
    const clamped = Math.max(36, h);
    if (!this.measured[index] || Math.abs(this.heights[index] - clamped) > 0.5) {
      this.heights[index] = clamped;
      this.measured[index] = true;
      this.rebuild();
    }
  }

  private rebuild() {
    this.offsets = new Array(this.heights.length + 1);
    let acc = 0;
    this.offsets[0] = 0;
    for (let i = 0; i < this.heights.length; i++) {
      acc += this.heights[i] + (i + 1 < this.heights.length ? this.spacing : 0);
      this.offsets[i + 1] = acc;
    }
  }

  get totalHeight(): number {
    return this.offsets[this.offsets.length - 1] ?? 0;
  }

  visibleRange(scrollY: number, viewportH: number, overscan = 4): [number, number] {
    const n = this.heights.length;
    if (n === 0) return [0, 0];
    const topY = Math.max(0, scrollY);
    const botY = topY + Math.max(1, viewportH);

    let lo = 0;
    let hi = n - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (this.offsets[mid + 1] <= topY) lo = mid + 1;
      else hi = mid;
    }
    const first = lo;

    lo = first;
    hi = n;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (this.offsets[mid] < botY) lo = mid + 1;
      else hi = mid;
    }
    const pastLast = lo;
    return [Math.max(0, first - overscan), Math.min(n, pastLast + overscan)];
  }
}
