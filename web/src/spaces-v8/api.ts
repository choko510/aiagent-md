import {
  ApiClientError,
  makeIdempotencyKey,
  type ApiClient,
  type ApprovalRow,
  type FullTaskView,
  type ModelCatalogResponse,
} from "../api/client";
import type {
  UiActivityFilter,
  UiActivityResponse,
  UiArtifactProjection,
  UiChannelDto,
  UiChatDto,
  UiMessageDto,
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

export async function listChannelMessages(api: ApiClient, channelId: string, limit = 200): Promise<UiMessageDto[]> {
  const res = await api<{ items: UiMessageDto[] }>(
    `/v1/ui/channels/${encodeURIComponent(channelId)}/messages?limit=${limit}`,
  );
  return res.items ?? [];
}

export async function postChannelMessage(
  api: ApiClient,
  channelId: string,
  body: {
    idempotencyKey?: string;
    content: string;
    role?: "user" | "assistant" | "system";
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

export async function listThreadMessages(api: ApiClient, threadId: string, limit = 200): Promise<UiMessageDto[]> {
  const res = await api<{ items: UiMessageDto[] }>(
    `/v1/ui/threads/${encodeURIComponent(threadId)}/messages?limit=${limit}`,
  );
  return res.items ?? [];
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
