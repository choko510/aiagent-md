import type { ApiClient, ModelCatalogItem, SessionInfo } from "../api/client";
import type { ActionIntentV1 } from "../ui-engine/types";
import type { BuiltInThemeId } from "../ui-engine/themes";
import type {
  ActiveLocation,
  ConsoleToolTarget,
  UiChannelDto,
  UiChatDto,
  UiMessageDto,
  UiProposalDto,
  UiSpaceDto,
  UploadAttachmentItem,
} from "./contracts";

export type HomeFlyoutProps = {
  open: boolean;
  pinned: boolean;
  chats: UiChatDto[];
  activeChatId: string | null;
  searchQuery: string;
  includeArchived: boolean;
  onSearchQueryChange: (q: string) => void;
  onToggleIncludeArchived: () => void;
  onSelectChat: (chatId: string) => void;
  onNewChat: () => void;
  onRenameChat: (chatId: string, newTitle: string) => Promise<void>;
  onTogglePinChat: (chatId: string, nextPinned: boolean) => Promise<void>;
  onToggleArchiveChat: (chatId: string, nextArchived: boolean) => Promise<void>;
  onDeleteChat: (chatId: string) => Promise<void>;
  onClose: (restoreFocus?: boolean) => void;
  onPointerEnterPanel: () => void;
  onPointerLeavePanel: () => void;
};

export type ChannelSidebarProps = {
  space: UiSpaceDto;
  channels: UiChannelDto[];
  activeChannelId: string;
  mobileOpen: boolean;
  onSelectChannel: (channelId: string) => void;
  onCreateChannel: (name: string) => Promise<void>;
  onRenameChannel: (channelId: string, name: string) => Promise<void>;
  onCloseMobileDrawer: () => void;
};

export type MessageFeedProps = {
  scopeKey?: string;
  mode: "home_empty" | "chat" | "space_channel";
  title: string;
  messages: UiMessageDto[];
  loading: boolean;
  hasMoreOlder?: boolean;
  loadingOlder?: boolean;
  onLoadOlder?: () => void;
  proposals: UiProposalDto[];
  onBranchThread: (msg: UiMessageDto) => void;
  onBranchChannel?: (msg: UiMessageDto) => void;
  onSaveToNote: (msg: UiMessageDto) => void;
  onProposeSpace?: (msg: UiMessageDto) => void;
  onAcceptProposal: (proposalId: string) => Promise<void>;
  onDismissProposal: (proposalId: string) => Promise<void>;
  onActionIntent: (intent: ActionIntentV1) => void;
  onOpenArtifact: (artifactId: string) => void;
  onOpenTaskExecution: (taskId: string) => void;
};

export type ComposerBoxProps = {
  draftKey: string;
  draftText: string;
  onDraftChange: (draftKey: string, text: string) => void;
  selectedModel: string;
  onSelectModel: (model: string) => void;
  models: ModelCatalogItem[];
  gatewayConnected: boolean;
  attachments: UploadAttachmentItem[];
  multimodalEnabled: boolean;
  multimodalDisabledReason: string | null;
  onAddFiles: (files: FileList | File[]) => void;
  onRetryAttachment: (localId: string) => void;
  onCancelAttachment: (localId: string) => void;
  onRemoveAttachment: (localId: string) => void;
  sending: boolean;
  centered?: boolean;
  placeholder?: string;
  onSubmit: () => Promise<void>;
};

export type SettingsModalProps = {
  open: boolean;
  session: SessionInfo | null;
  apiFetch: ApiClient;
  themeId: BuiltInThemeId;
  safeMode: boolean;
  onSelectTheme: (themeId: BuiltInThemeId) => void;
  onEmergencyResetTheme: () => void;
  onOpenClassicMode: () => void;
  onOpenConsoleTool: (tool: ConsoleToolTarget) => void;
  onLogin: (token: string) => Promise<boolean>;
  onLogout: () => Promise<void>;
  onRefreshSession: () => Promise<boolean>;
  onClose: () => void;
};

export type LocationSetter = (loc: ActiveLocation) => void;
