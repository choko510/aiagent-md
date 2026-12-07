import type { UiMessageDto } from "./contracts";

const STATUS_PRIORITY: Record<string, number> = {
  pending: 1,
  streaming: 2,
  failed: 3,
  final: 4,
};

function statusRank(status: UiMessageDto["deliveryStatus"]): number {
  return STATUS_PRIORITY[status ?? "final"] ?? 4;
}

function parseIsoComparable(iso: string): { ms: number; frac: string } {
  const ms = Date.parse(iso);
  const match = /\.(\d+)/.exec(iso);
  const frac = match ? match[1].padEnd(9, "0").slice(0, 9) : "000000000";
  return { ms: Number.isNaN(ms) ? 0 : ms, frac };
}

export function compareMessagesChronological(a: UiMessageDto, b: UiMessageDto): number {
  const ta = parseIsoComparable(a.createdAt);
  const tb = parseIsoComparable(b.createdAt);
  if (ta.ms !== tb.ms) return ta.ms - tb.ms;
  if (ta.frac !== tb.frac) return ta.frac < tb.frac ? -1 : 1;
  if (a.id < b.id) return -1;
  if (a.id > b.id) return 1;
  return 0;
}

function pickPreferredMessage(existing: UiMessageDto, incoming: UiMessageDto): UiMessageDto {
  const rankExisting = statusRank(existing.deliveryStatus);
  const rankIncoming = statusRank(incoming.deliveryStatus);
  if (rankIncoming > rankExisting) return incoming;
  if (rankExisting > rankIncoming) return existing;
  if (incoming.content.length === 0 && existing.content.length > 0) return existing;
  if (existing.content.length === 0 && incoming.content.length > 0) return incoming;

  const exUpd = existing.updatedAt ? parseIsoComparable(existing.updatedAt) : parseIsoComparable(existing.createdAt);
  const inUpd = incoming.updatedAt ? parseIsoComparable(incoming.updatedAt) : parseIsoComparable(incoming.createdAt);
  if (inUpd.ms !== exUpd.ms) return inUpd.ms >= exUpd.ms ? incoming : existing;
  if (inUpd.frac !== exUpd.frac) return inUpd.frac >= exUpd.frac ? incoming : existing;
  return incoming;
}

/**
 * Merges existing and incoming messages, deduplicating by `id` (preferring finalized
 * or newer non-empty content) and sorting chronologically by `(createdAt, id)`.
 */
export function mergeMessagesById(
  existing: readonly UiMessageDto[],
  incoming: readonly UiMessageDto[],
): UiMessageDto[] {
  const byId = new Map<string, UiMessageDto>();
  for (const msg of existing) {
    const prev = byId.get(msg.id);
    byId.set(msg.id, prev ? pickPreferredMessage(prev, msg) : msg);
  }
  for (const msg of incoming) {
    const prev = byId.get(msg.id);
    byId.set(msg.id, prev ? pickPreferredMessage(prev, msg) : msg);
  }
  const merged = Array.from(byId.values());
  merged.sort(compareMessagesChronological);
  return merged;
}
