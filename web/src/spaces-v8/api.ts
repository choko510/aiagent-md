import {
  ApiClientError,
  makeIdempotencyKey,
  type ApiClient,
  type ApprovalRow,
  type FullTaskView,
  type ModelCatalogResponse,
} from "../api/client";
import type {
  UiActiveRunStreamDto,
  UiActivityFilter,
  UiActivityResponse,
  UiArtifactProjection,
  UiChannelDto,
  UiChatDto,
  UiMessageDto,
  UiMessageListResult,
  UiMessagePageInfoDto,
  UiNoteDto,
  UiProposalDto,
  UiSpaceDto,
  UiThreadDto,
} from "./contracts";

export async function listChats(api: ApiClient, q?: string, includeArchived = false): Promise<UiChatDto[]> {
  const qs = new URLSearchParams();
  if (q && q.trim()) qs.set("q", q.trim());
  if (includeArchived) qs.set("includeArchived", "true");
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await api<{ items: UiChatDto[] }>(`/v1/ui/chats${suffix}`);
  return res.items ?? [];
}

export async function createChat(
  api: ApiClient,
  body: { title?: string; icon?: string | null; accent?: string | null; description?: string; pinned?: boolean },
): Promise<UiChatDto> {
  const res = await api<{ chat: UiChatDto }>("/v1/ui/chats", {
    method: "POST",
    body: JSON.stringify(body),
  });
  return res.chat;
}

export async function updateChat(
  api: ApiClient,
  chatId: string,
  patch: { title?: string; pinned?: boolean; archived?: boolean; expectedRevision?: number },
): Promise<UiChatDto> {
  const res = await api<{ chat: UiChatDto }>(`/v1/ui/chats/${encodeURIComponent(chatId)}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
  return res.chat;
}

export async function deleteChat(api: ApiClient, chatId: string): Promise<void> {
  await api(`/v1/ui/chats/${encodeURIComponent(chatId)}`, { method: "DELETE" });
}

export async function listSpaces(api: ApiClient, q?: string, includeArchived = false): Promise<UiSpaceDto[]> {
  const qs = new URLSearchParams();
  if (q && q.trim()) qs.set("q", q.trim());
  if (includeArchived) qs.set("includeArchived", "true");
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await api<{ items: UiSpaceDto[] }>(`/v1/ui/spaces${suffix}`);
  return res.items ?? [];
}

export async function createSpace(
  api: ApiClient,
  body: { name: string; icon?: string | null; accent?: string | null; description?: string; pinned?: boolean },
): Promise<{ space: UiSpaceDto; defaultChannel: UiChannelDto }> {
  return api<{ space: UiSpaceDto; defaultChannel: UiChannelDto }>("/v1/ui/spaces", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function updateSpace(
  api: ApiClient,
  spaceId: string,
  patch: { name?: string; pinned?: boolean; archived?: boolean; expectedRevision?: number },
): Promise<UiSpaceDto> {
  const res = await api<{ space: UiSpaceDto }>(`/v1/ui/spaces/${encodeURIComponent(spaceId)}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
  return res.space;
}

export async function listChannels(api: ApiClient, spaceId: string, includeArchived = false): Promise<UiChannelDto[]> {
  const suffix = includeArchived ? "?includeArchived=true" : "";
  const res = await api<{ items: UiChannelDto[] }>(`/v1/ui/spaces/${encodeURIComponent(spaceId)}/channels${suffix}`);
  return res.items ?? [];
}

export async function createChannel(
  api: ApiClient,
  spaceId: string,
  body: { name: string; description?: string; originChannelId?: string | null; originMessageId?: string | null },
): Promise<UiChannelDto> {
  const res = await api<{ channel: UiChannelDto }>(`/v1/ui/spaces/${encodeURIComponent(spaceId)}/channels`, {
    method: "POST",
    body: JSON.stringify(body),
  });
  return res.channel;
}

export type FetchMessagesOptions = {
  limit?: number;
  before?: string | null;
  after?: string | null;
};

function buildMessagesQuery(opts?: FetchMessagesOptions | number): { query: string; limit: number } {
  const normalized: FetchMessagesOptions = typeof opts === "number" ? { limit: opts } : (opts ?? {});
  const limit = normalized.limit ?? 50;
  const qs = new URLSearchParams();
  qs.set("limit", String(limit));
  if (normalized.before) qs.set("before", normalized.before);
  if (normalized.after) qs.set("after", normalized.after);
  return { query: qs.toString(), limit };
}

function normalizePageInfo(
  raw: Partial<UiMessagePageInfoDto> | undefined,
  fallbackLimit: number,
): UiMessagePageInfoDto {
  return {
    limit: raw?.limit ?? fallbackLimit,
    hasMoreOlder: Boolean(raw?.hasMoreOlder),
    hasMoreNewer: Boolean(raw?.hasMoreNewer),
    oldestCursor: raw?.oldestCursor ?? null,
    newestCursor: raw?.newestCursor ?? null,
    nextBeforeCursor: raw?.nextBeforeCursor ?? null,
    nextAfterCursor: raw?.nextAfterCursor ?? null,
  };
}

export async function fetchChannelMessages(
  api: ApiClient,
  channelId: string,
  opts?: FetchMessagesOptions | number,
): Promise<UiMessageListResult> {
  const { query, limit } = buildMessagesQuery(opts);
  const res = await api<{
    items: UiMessageDto[];
    activeRuns?: UiActiveRunStreamDto[];
    pageInfo?: Partial<UiMessagePageInfoDto>;
  }>(`/v1/ui/channels/${encodeURIComponent(channelId)}/messages?${query}`);
  return {
    items: res.items ?? [],
    activeRuns: res.activeRuns ?? [],
    pageInfo: normalizePageInfo(res.pageInfo, limit),
  };
}

export async function listChannelMessages(api: ApiClient, channelId: string, limit = 50): Promise<UiMessageDto[]> {
  const res = await fetchChannelMessages(api, channelId, { limit });
  return res.items;
}

export async function postChannelMessage(
  api: ApiClient,
  channelId: string,
  body: {
    idempotencyKey?: string;
    content: string;
    model?: string | null;
    profile?: string;
    artifactIds?: string[];
    uiSurface?: Record<string, unknown> | null;
    dispatchTask?: boolean;
  },
): Promise<{ message: UiMessageDto; replayed: boolean; taskDispatchError: { code: string; message: string } | null }> {
  return api(`/v1/ui/channels/${encodeURIComponent(channelId)}/messages`, {
    method: "POST",
    body: JSON.stringify({
      idempotencyKey: body.idempotencyKey ?? makeIdempotencyKey("msg"),
      ...body,
    }),
  });
}

export async function postStudioReply(
  api: ApiClient,
  channelId: string,
  body: {
    idempotencyKey?: string;
    content?: string;
    uiSurface: Record<string, unknown>;
    threadId?: string | null;
    releaseId?: string | null;
    draftId?: string | null;
  },
): Promise<{ message: UiMessageDto; replayed: boolean }> {
  return api(`/v1/ui/channels/${encodeURIComponent(channelId)}/studio-reply`, {
    method: "POST",
    body: JSON.stringify({
      idempotencyKey: body.idempotencyKey ?? makeIdempotencyKey("studio-reply"),
      ...body,
    }),
  });
}

export type ChannelStreamDeltaEvent = {
  runId: string;
  taskId: string | null;
  replyToMessageId: string | null;
  chunkId: string;
  cursor: string;
  seq: number;
  delta: string;
};

export type ChannelStreamRunStateEvent = {
  runId: string;
  taskId: string;
  state: string;
};

export async function streamChannelMessages(
  channelId: string,
  opts: {
    threadId?: string | null;
    taskId?: string | null;
    afterSeq?: number;
    afterCursor?: string | null;
    follow?: boolean;
    maxPolls?: number;
    signal?: AbortSignal;
    onDelta?: (ev: ChannelStreamDeltaEvent) => void;
    onState?: (ev: ChannelStreamRunStateEvent) => void;
    onFinal?: (message: UiMessageDto) => void;
  },
): Promise<{
  lastSeq: number;
  lastCursor: string | null;
  sawFinal: boolean;
  finalRunIds: string[];
  unauthorized: boolean;
}> {
  const qs = new URLSearchParams();
  if (opts.threadId) qs.set("threadId", opts.threadId);
  if (opts.taskId) qs.set("taskId", opts.taskId);
  const startSeq = Math.max(0, opts.afterSeq ?? 0);
  const startCursor = opts.afterCursor && opts.afterCursor.trim() ? opts.afterCursor.trim() : null;
  if (startCursor) {
    qs.set("afterCursor", startCursor);
  } else if (startSeq > 0) {
    qs.set("afterSeq", String(startSeq));
  }
  qs.set("follow", String(opts.follow ?? true));
  qs.set("maxPolls", String(opts.maxPolls ?? 40));

  const headers: Record<string, string> = {};
  if (startCursor) {
    headers["Last-Event-ID"] = startCursor;
  } else if (startSeq > 0) {
    headers["Last-Event-ID"] = String(startSeq);
  }
  const resp = await fetch(`/v1/ui/channels/${encodeURIComponent(channelId)}/stream?${qs.toString()}`, {
    credentials: "include",
    headers,
    signal: opts.signal,
  });
  if (resp.status === 401 || resp.status === 403 || resp.status === 404) {
    return {
      lastSeq: startSeq,
      lastCursor: startCursor,
      sawFinal: false,
      finalRunIds: [],
      unauthorized: resp.status === 401,
    };
  }
  if (!resp.ok || !resp.body) {
    throw new ApiClientError(resp.status, `STREAM_HTTP_${resp.status}`);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let lastSeq = startSeq;
  let lastCursor: string | null = startCursor;
  let sawFinal = false;
  const finalRunIds: string[] = [];

  const processFrames = (flush: boolean) => {
    const parts = buf.split(/\r?\n\r?\n/);
    buf = flush ? "" : (parts.pop() ?? "");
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
      if (!rawData) continue;
      try {
        const parsed = JSON.parse(rawData) as Record<string, unknown>;
        if (eventKind === "message.delta") {
          const seqVal = typeof parsed.seq === "number" ? parsed.seq : Number(idStr) || 0;
          if (seqVal > lastSeq) lastSeq = seqVal;
          const cursorVal =
            typeof parsed.cursor === "string" && parsed.cursor
              ? parsed.cursor
              : idStr && !/^\d+$/.test(idStr)
                ? idStr
                : "";
          if (cursorVal) lastCursor = cursorVal;
          const runIdVal = String(parsed.runId ?? "");
          const chunkIdVal =
            typeof parsed.chunkId === "string" && parsed.chunkId ? parsed.chunkId : `${runIdVal}:${seqVal}`;
          opts.onDelta?.({
            runId: runIdVal,
            taskId: typeof parsed.taskId === "string" ? parsed.taskId : null,
            replyToMessageId: typeof parsed.replyToMessageId === "string" ? parsed.replyToMessageId : null,
            chunkId: chunkIdVal,
            cursor: cursorVal,
            seq: seqVal,
            delta: String(parsed.delta ?? ""),
          });
        } else if (eventKind === "run.state") {
          opts.onState?.({
            runId: String(parsed.runId ?? ""),
            taskId: String(parsed.taskId ?? ""),
            state: String(parsed.state ?? ""),
          });
        } else if (eventKind === "message.final") {
          const msg = parsed.message as UiMessageDto | undefined;
          if (msg && msg.id) {
            sawFinal = true;
            if (msg.runId) {
              finalRunIds.push(msg.runId);
            }
            opts.onFinal?.(msg);
          }
        }
      } catch {
        // Ignore malformed SSE frame
      }
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    const chunk = decoder.decode(value, { stream: true });
    if (chunk) {
      buf += chunk;
      processFrames(false);
    }
  }
  buf += decoder.decode();
  processFrames(true);

  return { lastSeq, lastCursor, sawFinal, finalRunIds, unauthorized: false };
}

export async function listThreads(api: ApiClient, channelId: string): Promise<UiThreadDto[]> {
  const res = await api<{ items: UiThreadDto[] }>(`/v1/ui/channels/${encodeURIComponent(channelId)}/threads`);
  return res.items ?? [];
}

export async function createThread(
  api: ApiClient,
  channelId: string,
  body: { title: string; originMessageId?: string | null },
): Promise<UiThreadDto> {
  const res = await api<{ thread: UiThreadDto }>(`/v1/ui/channels/${encodeURIComponent(channelId)}/threads`, {
    method: "POST",
    body: JSON.stringify(body),
  });
  return res.thread;
}

export async function fetchThreadMessages(
  api: ApiClient,
  threadId: string,
  opts?: FetchMessagesOptions | number,
): Promise<UiMessageListResult> {
  const { query, limit } = buildMessagesQuery(opts);
  const res = await api<{
    items: UiMessageDto[];
    activeRuns?: UiActiveRunStreamDto[];
    pageInfo?: Partial<UiMessagePageInfoDto>;
  }>(`/v1/ui/threads/${encodeURIComponent(threadId)}/messages?${query}`);
  return {
    items: res.items ?? [],
    activeRuns: res.activeRuns ?? [],
    pageInfo: normalizePageInfo(res.pageInfo, limit),
  };
}

export async function listThreadMessages(api: ApiClient, threadId: string, limit = 50): Promise<UiMessageDto[]> {
  const res = await fetchThreadMessages(api, threadId, { limit });
  return res.items;
}

export async function postThreadMessage(
  api: ApiClient,
  threadId: string,
  body: {
    idempotencyKey?: string;
    content: string;
    model?: string | null;
    artifactIds?: string[];
    dispatchTask?: boolean;
  },
): Promise<{ message: UiMessageDto; replayed: boolean; taskDispatchError: { code: string; message: string } | null }> {
  return api(`/v1/ui/threads/${encodeURIComponent(threadId)}/messages`, {
    method: "POST",
    body: JSON.stringify({
      idempotencyKey: body.idempotencyKey ?? makeIdempotencyKey("tmsg"),
      ...body,
    }),
  });
}

export async function listNotes(
  api: ApiClient,
  scopeKind: "personal_chat" | "space" | "channel" | "thread",
  scopeId: string,
): Promise<UiNoteDto[]> {
  const qs = new URLSearchParams({ scopeKind, scopeId });
  const res = await api<{ items: UiNoteDto[] }>(`/v1/ui/notes?${qs.toString()}`);
  return res.items ?? [];
}

export async function createNote(
  api: ApiClient,
  body: {
    scopeKind: "personal_chat" | "space" | "channel" | "thread";
    scopeId: string;
    sourceMessageId?: string | null;
    title: string;
    body: string;
    shareScope?: "private" | "space" | "channel";
  },
): Promise<UiNoteDto> {
  const res = await api<{ note: UiNoteDto }>("/v1/ui/notes", {
    method: "POST",
    body: JSON.stringify(body),
  });
  return res.note;
}

export async function deleteNote(api: ApiClient, noteId: string): Promise<void> {
  await api(`/v1/ui/notes/${encodeURIComponent(noteId)}`, { method: "DELETE" });
}

export async function createSpaceProposal(
  api: ApiClient,
  channelId: string,
  body: { title: string; description?: string; messageIds?: string[]; idempotencyKey?: string },
): Promise<{ proposal: UiProposalDto; replayed: boolean }> {
  return api(`/v1/ui/channels/${encodeURIComponent(channelId)}/proposals`, {
    method: "POST",
    body: JSON.stringify({
      idempotencyKey: body.idempotencyKey ?? makeIdempotencyKey("prop"),
      ...body,
    }),
  });
}

export async function acceptSpaceProposal(
  api: ApiClient,
  proposalId: string,
): Promise<{
  proposal: UiProposalDto;
  space: UiSpaceDto | null;
  createdSpaceId?: string;
  defaultChannelId?: string | null;
  defaultChannel?: UiChannelDto;
  copiedMessageCount?: number;
  idempotentReplay: boolean;
}> {
  return api(`/v1/ui/proposals/${encodeURIComponent(proposalId)}/accept`, { method: "POST" });
}

export async function dismissSpaceProposal(api: ApiClient, proposalId: string): Promise<UiProposalDto> {
  const res = await api<{ proposal: UiProposalDto }>(`/v1/ui/proposals/${encodeURIComponent(proposalId)}/dismiss`, {
    method: "POST",
  });
  return res.proposal;
}

export async function getActivity(
  api: ApiClient,
  filter: UiActivityFilter = "all",
  limit = 100,
): Promise<UiActivityResponse> {
  return api<UiActivityResponse>(`/v1/ui/activity?filter=${encodeURIComponent(filter)}&limit=${limit}`);
}

export async function listArtifacts(
  api: ApiClient,
  scopeKind?: "personal_chat" | "space" | "channel" | "thread",
  scopeId?: string,
): Promise<UiArtifactProjection[]> {
  const qs = new URLSearchParams();
  if (scopeKind && scopeId) {
    qs.set("scopeKind", scopeKind);
    qs.set("scopeId", scopeId);
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await api<{ items: UiArtifactProjection[] }>(`/v1/ui/artifacts${suffix}`);
  return res.items ?? [];
}

export async function fetchAllowedModels(api: ApiClient): Promise<ModelCatalogResponse | null> {
  try {
    return await api<ModelCatalogResponse>("/v1/models");
  } catch (err) {
    if (err instanceof ApiClientError && (err.status === 404 || err.status === 501 || err.status === 503)) {
      return null;
    }
    throw err;
  }
}

export async function fetchFullTask(api: ApiClient, taskId: string): Promise<FullTaskView> {
  return api<FullTaskView>(`/v1/tasks/${encodeURIComponent(taskId)}`);
}

export async function controlTask(
  api: ApiClient,
  taskId: string,
  action: "cancel" | "pause" | "resume",
): Promise<Record<string, unknown>> {
  return api(`/v1/tasks/${encodeURIComponent(taskId)}/${action}`, {
    method: "POST",
    body: JSON.stringify({ idempotencyKey: makeIdempotencyKey(`task-${action}`) }),
  });
}

export async function controlWatch(
  api: ApiClient,
  watchId: string,
  action: "pause" | "resume" | "retire",
): Promise<Record<string, unknown>> {
  return api(`/v1/watches/${encodeURIComponent(watchId)}/${action}`, {
    method: "POST",
    body: JSON.stringify({ idempotencyKey: makeIdempotencyKey(`watch-${action}`) }),
  });
}

export async function decideApproval(
  api: ApiClient,
  approval: ApprovalRow,
  decision: "APPROVED" | "REJECTED",
): Promise<{ status: string; reconciliationRequired?: boolean }> {
  return api(`/v1/approvals/${encodeURIComponent(approval.id)}/decision`, {
    method: "POST",
    body: JSON.stringify({
      schemaVersion: "1.0",
      decision,
      requestSha256: approval.requestSha256,
      recordVersion: approval.recordVersion,
      goalRevision: approval.goalRevision,
      idempotencyKey: makeIdempotencyKey(`apr-${decision.toLowerCase()}`),
    }),
  });
}
