import type { ApiClient, ApprovalRow, SessionInfo } from "../api/client";

export type UiChatDto = {
  id: string;
  kind: "personal";
  title: string;
  icon: string | null;
  accent: string | null;
  description: string;
  pinned: boolean;
  archived: boolean;
  revision: number;
  defaultChannelId: string | null;
  createdAt: string;
  updatedAt: string;
};

export type UiSpaceDto = {
  id: string;
  kind: "space";
  name: string;
  icon: string | null;
  accent: string | null;
  description: string;
  pinned: boolean;
  archived: boolean;
  revision: number;
  defaultChannelId: string | null;
  channelCount: number;
  createdAt: string;
  updatedAt: string;
};

export type UiChannelDto = {
  id: string;
  spaceId: string;
  kind: "main" | "channel";
  name: string;
  description: string;
  originChannelId: string | null;
  originMessageId: string | null;
  isDefault: boolean;
  pinned: boolean;
  archived: boolean;
  revision: number;
  createdAt: string;
  updatedAt: string;
};

export type UiThreadDto = {
  id: string;
  spaceId: string;
  channelId: string;
  originMessageId: string | null;
  title: string;
  revision: number;
  createdAt: string;
  updatedAt: string;
};

export type UiMessageDto = {
  id: string;
  spaceId: string;
  channelId: string;
  threadId: string | null;
  role: "user" | "assistant" | "system";
  content: string;
  taskId: string | null;
  runId: string | null;
  artifactIds: string[];
  uiSurface: Record<string, unknown> | null;
  proposalId: string | null;
  idempotencyKey: string | null;
  replyToMessageId?: string | null;
  deliveryStatus?: "pending" | "streaming" | "final" | "failed";
  createdAt: string;
  updatedAt?: string;
};

export type UiActiveRunStreamDto = {
  runId: string;
  taskId: string;
  replyToMessageId: string | null;
  status: string;
  provisionalContent: string;
  chunkIds?: string[];
  nextCursor?: string | null;
};

export type UiMessagePageInfoDto = {
  limit: number;
  hasMoreOlder: boolean;
  hasMoreNewer: boolean;
  oldestCursor: string | null;
  newestCursor: string | null;
  nextBeforeCursor: string | null;
  nextAfterCursor: string | null;
};

export type UiMessageListResult = {
  items: UiMessageDto[];
  activeRuns: UiActiveRunStreamDto[];
  pageInfo: UiMessagePageInfoDto;
};

export type UiNoteDto = {
  id: string;
  scopeKind: "personal_chat" | "space" | "channel" | "thread";
  scopeId: string;
  sourceMessageId: string | null;
  title: string;
  body: string;
  shareScope: "private" | "space" | "channel";
  revision: number;
  createdAt: string;
  updatedAt: string;
};

export type UiProposalDto = {
  id: string;
  sourceChannelId: string;
  idempotencyKey: string;
  title: string;
  payload: Record<string, unknown>;
  status: "pending" | "accepted" | "dismissed";
  createdSpaceId: string | null;
  createdAt: string;
  resolvedAt: string | null;
};

export type UiActivityBadgeCounts = {
  pendingApprovals: number;
  runningRuns: number;
  activeWatches: number;
};

export type UiActivityFilter = "all" | "running" | "watch" | "approval" | "completed";

export type UiActivityItem = {
  id: string;
  kind: "run" | "approval" | "watch";
  title: string;
  status: string;
  taskId?: string;
  runId?: string | null;
  watchId?: string;
  taskState?: string;
  profile?: string;
  reconciliationRequired?: boolean;
  unknownEffectCount?: number;
  stale?: boolean;
  timedOut?: boolean;
  errorCode?: string | null;
  toolKey?: string;
  decision?: string;
  expired?: boolean;
  staleGoal?: boolean;
  recordVersion?: string;
  expiresAt?: string | null;
  active?: boolean;
  lifecycleState?: string;
  targetUrl?: string | null;
  nextRunUtc?: string | null;
  autoDispatchEnabled?: boolean;
  createdAt: string;
  updatedAt: string;
  spaceId: string | null;
  channelId: string | null;
  chatId: string | null;
  threadId: string | null;
};

export type UiActivityResponse = {
  schemaVersion: string;
  filter: UiActivityFilter;
  badgeCounts: UiActivityBadgeCounts;
  items: UiActivityItem[];
};

export type UiArtifactProjection = {
  id: string;
  artifactKind: "generated" | "multimodal" | "web_extraction";
  title: string;
  format: string;
  mimeType: string;
  byteLength: number;
  status: string;
  taskId: string | null;
  runId: string | null;
  createdAt: string;
  expiresAt: string | null;
  spaceId: string | null;
  channelId: string | null;
  chatId: string | null;
  threadId: string | null;
  messageId: string | null;
};

export type UploadAttachmentItem = {
  localId: string;
  fileName: string;
  sizeBytes: number;
  mimeType: string;
  status: "queued" | "uploading" | "verifying" | "uploaded" | "failed" | "cancelled";
  progressPct: number;
  artifactId: string | null;
  errorMessage: string | null;
};

export type ConsoleToolTarget =
  | "tasks"
  | "development"
  | "browser"
  | "device"
  | "memory"
  | "connectors"
  | "marketplace"
  | "installed"
  | "multimodal"
  | "settings";

export type RightPanelTab = "threads" | "notes" | "artifacts" | "runs";

export type ActiveLocation =
  | { mode: "home"; chatId: string | null; channelId: string | null }
  | { mode: "space"; spaceId: string; channelId: string };

export type SseConnectionState = "idle" | "connecting" | "live" | "reconnecting" | "resyncing" | "closed" | "error";

export type TaskExecutionEventItem = {
  id: string;
  kind: string;
  offset: number;
  occurredAt: string;
  payload: Record<string, unknown>;
};

export type ApprovalDialogTarget = {
  taskId: string;
  approval: ApprovalRow;
  originTitle?: string;
};

export type V8SharedContext = {
  apiFetch: ApiClient;
  session: SessionInfo | null;
  onRefreshSession: () => Promise<boolean>;
};
