import {
  type CanonicalUiSurfaceV1,
  MAX_ACTIVE_SURFACES,
  MAX_AGGREGATE_UPDATES_PER_SEC,
  MAX_GLOBAL_QUEUED_UPDATES,
  MIN_SURFACE_UPDATE_INTERVAL_MS,
  RejectCode,
  type StreamApplyResult,
  type StreamFrame,
  type SurfaceStreamState,
} from "./types";
import { IDENTIFIER_RE, validateSurface } from "./validator";

interface QueuedFrame {
  readonly surfaceId: string;
  readonly seq: number;
  readonly kind: "snapshot" | "patch";
  readonly frame: Record<string, unknown>;
}

class PatchError extends Error {
  readonly code: RejectCode;

  constructor(code: RejectCode, message: string) {
    super(message);
    this.code = code;
  }
}

function isPlainObj(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function isInt(v: unknown): v is number {
  return typeof v === "number" && Number.isInteger(v);
}

function cloneJson<T>(v: T): T {
  return JSON.parse(JSON.stringify(v)) as T;
}

function applyPatchOps(
  baseSurface: CanonicalUiSurfaceV1,
  ops: readonly unknown[],
  newRevision: number,
): Record<string, unknown> {
  const candidate = cloneJson(baseSurface) as unknown as Record<string, unknown>;
  candidate.revision = newRevision;
  let nodes = Array.isArray(candidate.nodes)
    ? ([...(candidate.nodes as Record<string, unknown>[])] as Record<string, unknown>[])
    : [];
  let nodeIndex = new Map<string, number>();
  const rebuildIndex = (): void => {
    nodeIndex = new Map<string, number>();
    nodes.forEach((n, idx) => {
      if (isPlainObj(n) && typeof n.id === "string") {
        nodeIndex.set(n.id, idx);
      }
    });
  };
  rebuildIndex();

  for (const rawOp of ops) {
    if (!isPlainObj(rawOp)) {
      throw new PatchError(RejectCode.INVALID_STREAM_PATCH, "patch op must be object");
    }
    const op = rawOp.op;
    if (op === "replace_data_model") {
      if (!isPlainObj(rawOp.dataModel)) {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, "replace_data_model requires object dataModel");
      }
      candidate.dataModel = cloneJson(rawOp.dataModel);
    } else if (op === "set_fallback_text") {
      if (typeof rawOp.fallbackText !== "string" || rawOp.fallbackText.length === 0) {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, "set_fallback_text requires non-empty string");
      }
      candidate.fallbackText = rawOp.fallbackText;
    } else if (op === "update_node_props") {
      const nid = rawOp.nodeId;
      const propsPatch = rawOp.props;
      const idx = typeof nid === "string" ? nodeIndex.get(nid) : undefined;
      if (idx === undefined || !isPlainObj(propsPatch)) {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, "update_node_props requires valid nodeId and props");
      }
      const targetNode = { ...nodes[idx] };
      const existingProps = isPlainObj(targetNode.props) ? targetNode.props : {};
      targetNode.props = { ...existingProps, ...cloneJson(propsPatch) };
      nodes[idx] = targetNode;
    } else if (op === "replace_node") {
      const newNode = rawOp.node;
      if (!isPlainObj(newNode) || typeof newNode.id !== "string") {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, "replace_node requires node with id");
      }
      const idx = nodeIndex.get(newNode.id);
      if (idx === undefined) {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, `replace_node target missing: ${newNode.id}`);
      }
      nodes[idx] = cloneJson(newNode);
    } else if (op === "upsert_node") {
      const newNode = rawOp.node;
      if (!isPlainObj(newNode) || typeof newNode.id !== "string") {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, "upsert_node requires node with id");
      }
      const idx = nodeIndex.get(newNode.id);
      if (idx !== undefined) {
        nodes[idx] = cloneJson(newNode);
      } else {
        nodeIndex.set(newNode.id, nodes.length);
        nodes.push(cloneJson(newNode));
      }
    } else if (op === "remove_node") {
      const nid = rawOp.nodeId;
      if (typeof nid !== "string" || !nodeIndex.has(nid)) {
        throw new PatchError(RejectCode.INVALID_STREAM_PATCH, `remove_node target missing: ${String(nid)}`);
      }
      nodes = nodes.filter((n) => n.id !== nid);
      rebuildIndex();
    } else {
      throw new PatchError(RejectCode.INVALID_STREAM_PATCH, `unknown patch op: ${String(op)}`);
    }
  }

  candidate.nodes = nodes;
  return candidate;
}

export class SurfaceUpdateQueue {
  readonly maxActiveSurfaces: number;
  readonly maxQueuedUpdates: number;
  readonly maxAggregatePerSec: number;
  readonly minSurfaceIntervalMs: number;

  readonly surfaces = new Map<string, SurfaceStreamState>();
  private queue: QueuedFrame[] = [];
  private globalApplyTimestampsMs: number[] = [];
  private readonly lastSurfaceApplyMs = new Map<string, number>();
  coalescedCount = 0;

  constructor(options?: {
    maxActiveSurfaces?: number;
    maxQueuedUpdates?: number;
    maxAggregatePerSec?: number;
    minSurfaceIntervalMs?: number;
  }) {
    this.maxActiveSurfaces = options?.maxActiveSurfaces ?? MAX_ACTIVE_SURFACES;
    this.maxQueuedUpdates = options?.maxQueuedUpdates ?? MAX_GLOBAL_QUEUED_UPDATES;
    this.maxAggregatePerSec = options?.maxAggregatePerSec ?? MAX_AGGREGATE_UPDATES_PER_SEC;
    this.minSurfaceIntervalMs = options?.minSurfaceIntervalMs ?? MIN_SURFACE_UPDATE_INTERVAL_MS;
  }

  activeSurfaceCount(): number {
    return this.surfaces.size;
  }

  queuedCount(): number {
    return this.queue.length;
  }

  closeSurface(surfaceId: string): void {
    this.surfaces.delete(surfaceId);
    this.lastSurfaceApplyMs.delete(surfaceId);
    this.queue = this.queue.filter((item) => item.surfaceId !== surfaceId);
  }

  getLastValidSurface(surfaceId: string): CanonicalUiSurfaceV1 | null {
    const st = this.surfaces.get(surfaceId);
    if (!st || !st.lastValidSurface) return null;
    return cloneJson(st.lastValidSurface);
  }

  applyFrame(frameInput: StreamFrame | Record<string, unknown>): StreamApplyResult {
    const frame = frameInput as Record<string, unknown>;
    const surfaceId = frame.surfaceId;
    if (typeof surfaceId !== "string" || !IDENTIFIER_RE.test(surfaceId)) {
      return {
        accepted: false,
        surfaceId: String(surfaceId ?? ""),
        revision: null,
        lastSeq: null,
        needsResync: false,
        rejectCode: RejectCode.INVALID_SURFACE_META,
        message: "invalid frame surfaceId",
      };
    }

    const isNew = !this.surfaces.has(surfaceId);
    if (isNew && this.surfaces.size >= this.maxActiveSurfaces) {
      return {
        accepted: false,
        surfaceId,
        revision: null,
        lastSeq: null,
        needsResync: false,
        rejectCode: RejectCode.MAX_ACTIVE_SURFACES_EXCEEDED,
        message: `active surface count limit (${this.maxActiveSurfaces}) reached`,
      };
    }

    let state = this.surfaces.get(surfaceId);
    if (!state) {
      state = {
        surfaceId,
        lastSeq: null,
        lastValidSurface: null,
        needsResync: false,
        lastErrorCode: null,
      };
      this.surfaces.set(surfaceId, state);
    }

    const currentRevision = state.lastValidSurface ? state.lastValidSurface.revision : null;
    const seq = frame.seq;
    if (!isInt(seq) || seq < 1) {
      state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
      return {
        accepted: false,
        surfaceId,
        revision: currentRevision,
        lastSeq: state.lastSeq,
        needsResync: state.needsResync,
        rejectCode: RejectCode.INVALID_STREAM_PATCH,
        message: "frame seq must be positive integer",
      };
    }

    if (state.lastSeq !== null && seq <= state.lastSeq) {
      state.lastErrorCode = RejectCode.DUPLICATE_STREAM_SEQ;
      return {
        accepted: false,
        surfaceId,
        revision: currentRevision,
        lastSeq: state.lastSeq,
        needsResync: state.needsResync,
        rejectCode: RejectCode.DUPLICATE_STREAM_SEQ,
        message: `duplicate or stale seq ${seq} <= ${state.lastSeq}`,
      };
    }

    const kind = frame.kind;
    if (kind === "snapshot") {
      const rawOrObj = frame.surface;
      if (rawOrObj === undefined || rawOrObj === null) {
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "snapshot frame missing surface",
        };
      }
      const res = validateSurface(rawOrObj as string | Record<string, unknown>);
      if (!res.valid || !res.value) {
        state.lastErrorCode = res.rejectCode;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: res.rejectCode,
          message: res.message,
        };
      }
      if (res.value.surfaceId !== surfaceId) {
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "snapshot surfaceId mismatch",
        };
      }
      if (frame.revision !== undefined && frame.revision !== res.value.revision) {
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "snapshot frame revision mismatch",
        };
      }
      if (currentRevision !== null && res.value.revision < currentRevision) {
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "snapshot revision regression rejected",
        };
      }

      state.lastValidSurface = res.value;
      state.lastSeq = seq;
      state.needsResync = false;
      state.lastErrorCode = null;
      return {
        accepted: true,
        surfaceId,
        revision: res.value.revision,
        lastSeq: state.lastSeq,
        needsResync: false,
        rejectCode: null,
        message: null,
      };
    }

    if (kind === "patch") {
      if (!state.lastValidSurface || state.lastSeq === null || currentRevision === null) {
        state.needsResync = true;
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: null,
          lastSeq: null,
          needsResync: true,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "patch received before initial snapshot",
        };
      }
      if (seq !== state.lastSeq + 1) {
        state.needsResync = true;
        state.lastErrorCode = RejectCode.OUT_OF_ORDER_STREAM_SEQ;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: true,
          rejectCode: RejectCode.OUT_OF_ORDER_STREAM_SEQ,
          message: `out-of-order patch seq ${seq}; expected ${state.lastSeq + 1}`,
        };
      }
      const baseRev = frame.baseRevision;
      if (!isInt(baseRev) || baseRev !== currentRevision) {
        state.lastErrorCode = RejectCode.BASE_REVISION_MISMATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.BASE_REVISION_MISMATCH,
          message: `baseRevision ${String(baseRev)} != current ${currentRevision}`,
        };
      }
      const newRev = frame.revision;
      if (!isInt(newRev) || newRev <= currentRevision) {
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "patch revision must strictly increase",
        };
      }
      const ops = frame.ops;
      if (!Array.isArray(ops) || ops.length === 0) {
        state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: RejectCode.INVALID_STREAM_PATCH,
          message: "patch requires non-empty ops list",
        };
      }

      let candidate: Record<string, unknown>;
      try {
        candidate = applyPatchOps(state.lastValidSurface, ops, newRev);
      } catch (err) {
        if (err instanceof PatchError) {
          state.lastErrorCode = err.code;
          return {
            accepted: false,
            surfaceId,
            revision: currentRevision,
            lastSeq: state.lastSeq,
            needsResync: state.needsResync,
            rejectCode: err.code,
            message: err.message,
          };
        }
        throw err;
      }

      const res = validateSurface(candidate);
      if (!res.valid || !res.value) {
        state.lastErrorCode = res.rejectCode;
        return {
          accepted: false,
          surfaceId,
          revision: currentRevision,
          lastSeq: state.lastSeq,
          needsResync: state.needsResync,
          rejectCode: res.rejectCode,
          message: res.message,
        };
      }

      state.lastValidSurface = res.value;
      state.lastSeq = seq;
      state.needsResync = false;
      state.lastErrorCode = null;
      return {
        accepted: true,
        surfaceId,
        revision: res.value.revision,
        lastSeq: state.lastSeq,
        needsResync: false,
        rejectCode: null,
        message: null,
      };
    }

    state.lastErrorCode = RejectCode.INVALID_STREAM_PATCH;
    return {
      accepted: false,
      surfaceId,
      revision: currentRevision,
      lastSeq: state.lastSeq,
      needsResync: state.needsResync,
      rejectCode: RejectCode.INVALID_STREAM_PATCH,
      message: `unknown stream frame kind: ${String(kind)}`,
    };
  }

  enqueue(frameInput: StreamFrame | Record<string, unknown>): { ok: boolean; rejectCode: RejectCode | null } {
    const frame = frameInput as Record<string, unknown>;
    const surfaceId = frame.surfaceId;
    if (typeof surfaceId !== "string" || !IDENTIFIER_RE.test(surfaceId)) {
      return { ok: false, rejectCode: RejectCode.INVALID_SURFACE_META };
    }

    const knownSurfaces = new Set<string>(this.surfaces.keys());
    for (const item of this.queue) {
      knownSurfaces.add(item.surfaceId);
    }
    if (!knownSurfaces.has(surfaceId) && knownSurfaces.size >= this.maxActiveSurfaces) {
      return { ok: false, rejectCode: RejectCode.MAX_ACTIVE_SURFACES_EXCEEDED };
    }

    const seq = frame.seq;
    const kind = frame.kind;
    if (!isInt(seq) || seq < 1 || (kind !== "snapshot" && kind !== "patch")) {
      return { ok: false, rejectCode: RejectCode.INVALID_STREAM_PATCH };
    }

    if (kind === "snapshot") {
      const kept: QueuedFrame[] = [];
      let removed = 0;
      for (const item of this.queue) {
        if (item.surfaceId === surfaceId && item.seq < seq) {
          removed++;
        } else {
          kept.push(item);
        }
      }
      if (removed > 0) {
        this.queue = kept;
        this.coalescedCount += removed;
      }
    }

    if (this.queue.length >= this.maxQueuedUpdates) {
      return { ok: false, rejectCode: RejectCode.QUEUE_OVERFLOW };
    }

    this.queue.push({
      surfaceId,
      seq,
      kind,
      frame: cloneJson(frame),
    });
    return { ok: true, rejectCode: null };
  }

  drain(nowMs: number): StreamApplyResult[] {
    while (this.globalApplyTimestampsMs.length > 0 && nowMs - this.globalApplyTimestampsMs[0] >= 1000) {
      this.globalApplyTimestampsMs.shift();
    }

    const results: StreamApplyResult[] = [];
    const remaining: QueuedFrame[] = [];

    for (const item of this.queue) {
      if (this.globalApplyTimestampsMs.length >= this.maxAggregatePerSec) {
        remaining.push(item);
        continue;
      }
      const lastMs = this.lastSurfaceApplyMs.get(item.surfaceId);
      if (lastMs !== undefined && nowMs - lastMs < this.minSurfaceIntervalMs) {
        remaining.push(item);
        continue;
      }

      const res = this.applyFrame(item.frame);
      results.push(res);
      this.globalApplyTimestampsMs.push(nowMs);
      this.lastSurfaceApplyMs.set(item.surfaceId, nowMs);
    }

    this.queue = remaining;
    return results;
  }
}
