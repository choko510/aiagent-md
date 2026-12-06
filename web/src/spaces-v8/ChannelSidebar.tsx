import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import type { ChannelSidebarProps } from "./componentContracts";
import type { UiChannelDto } from "./contracts";

export default function ChannelSidebar({
  space,
  channels,
  activeChannelId,
  mobileOpen,
  onSelectChannel,
  onCreateChannel,
  onRenameChannel,
  onCloseMobileDrawer,
}: ChannelSidebarProps) {
  const [createOpen, setCreateOpen] = useState(false);
  const [newChannelName, setNewChannelName] = useState("");
  const [creating, setCreating] = useState(false);

  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [renamingBusy, setRenamingBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const createComposingRef = useRef(false);
  const renameComposingRef = useRef(false);

  useEffect(() => {
    setCreateOpen(false);
    setNewChannelName("");
    setCreating(false);
    setRenamingId(null);
    setRenameDraft("");
    setRenamingBusy(false);
    setErrorMsg(null);
  }, [space.id]);

  const orderedChannels = useMemo(() => {
    return [...channels]
      .filter((ch) => !ch.archived)
      .sort((a, b) => {
        const aDefault = a.isDefault || a.kind === "main";
        const bDefault = b.isDefault || b.kind === "main";
        if (aDefault !== bDefault) return aDefault ? -1 : 1;
        return a.createdAt.localeCompare(b.createdAt);
      });
  }, [channels]);

  const channelById = useMemo(() => {
    const map = new Map<string, UiChannelDto>();
    for (const ch of channels) {
      map.set(ch.id, ch);
    }
    return map;
  }, [channels]);

  const handleCreateSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = newChannelName.trim();
    if (!trimmed || creating) return;
    setCreating(true);
    setErrorMsg(null);
    try {
      await onCreateChannel(trimmed);
      setNewChannelName("");
      setCreateOpen(false);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "チャンネルの作成に失敗しました");
    } finally {
      setCreating(false);
    }
  };

  const handleRenameSubmit = async (e: FormEvent, channelId: string) => {
    e.preventDefault();
    const trimmed = renameDraft.trim();
    if (!trimmed || renamingBusy) return;
    setRenamingBusy(true);
    setErrorMsg(null);
    try {
      await onRenameChannel(channelId, trimmed);
      setRenamingId(null);
      setRenameDraft("");
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "チャンネル名の変更に失敗しました");
    } finally {
      setRenamingBusy(false);
    }
  };

  return (
    <nav
      id="v8-channels"
      className={`v8-channels ${mobileOpen ? "mobile-open" : ""}`}
      aria-label={`${space.name} チャンネル一覧`}
      data-testid="v8-channels"
    >
      <div className="v8-chan-top">
        <div className="v8-chan-space-head">
          {space.icon && (
            <span className="v8-chan-space-icon" aria-hidden="true">
              {space.icon}
            </span>
          )}
          <strong className="v8-chan-space-name" title={space.description || space.name}>
            {space.name}
          </strong>
        </div>
        <button
          type="button"
          id="v8-close-drawer"
          className="v8-mobile-only v8-icon-btn v8-close-drawer-btn"
          data-testid="v8-close-drawer"
          aria-label="チャンネル一覧を閉じる"
          onClick={onCloseMobileDrawer}
        >
          ← 戻る
        </button>
      </div>

      <div className="v8-chan-body">
        <div className="v8-chan-group-row">
          <span className="v8-chan-group">テキストチャンネル</span>
          <button
            type="button"
            className="v8-chan-add-btn"
            data-testid="v8-create-channel-toggle"
            aria-expanded={createOpen}
            onClick={() => {
              setErrorMsg(null);
              setCreateOpen((prev) => !prev);
            }}
          >
            + チャンネル作成
          </button>
        </div>

        {createOpen && (
          <form
            className="v8-chan-inline-form"
            data-testid="v8-create-channel-form"
            onSubmit={(e) => void handleCreateSubmit(e)}
          >
            <input
              type="text"
              className="v8-ir-input"
              placeholder="チャンネル名 (例: 宿泊・移動)"
              aria-label="新しいチャンネル名"
              maxLength={128}
              autoFocus
              value={newChannelName}
              data-testid="v8-create-channel-input"
              onCompositionStart={() => {
                createComposingRef.current = true;
              }}
              onCompositionEnd={() => {
                createComposingRef.current = false;
              }}
              onKeyDown={(e) => {
                if (
                  e.key === "Enter" &&
                  (createComposingRef.current || e.nativeEvent.isComposing || e.keyCode === 229)
                ) {
                  e.preventDefault();
                } else if (e.key === "Escape") {
                  e.preventDefault();
                  setCreateOpen(false);
                  setNewChannelName("");
                }
              }}
              onChange={(e) => setNewChannelName(e.target.value)}
            />
            <div className="v8-inline-form-actions">
              <button
                type="submit"
                className="v8-pill-btn on"
                disabled={creating || !newChannelName.trim()}
                data-testid="v8-create-channel-submit"
              >
                {creating ? "作成中..." : "作成"}
              </button>
              <button
                type="button"
                className="v8-pill-btn"
                disabled={creating}
                data-testid="v8-create-channel-cancel"
                onClick={() => {
                  setCreateOpen(false);
                  setNewChannelName("");
                }}
              >
                キャンセル
              </button>
            </div>
          </form>
        )}

        {errorMsg && (
          <div className="v8-inline-error" role="alert" data-testid="v8-channel-error">
            {errorMsg}
          </div>
        )}

        <div className="v8-chan-list" role="list">
          {orderedChannels.map((ch) => {
            const selected = activeChannelId === ch.id;
            const isDefault = ch.isDefault || ch.kind === "main";
            const isRenaming = renamingId === ch.id;
            const originChannel = ch.originChannelId ? channelById.get(ch.originChannelId) : undefined;
            const hasOrigin = Boolean(ch.originChannelId || ch.originMessageId);

            return (
              <div
                key={ch.id}
                role="listitem"
                className={`v8-chan-item ${selected ? "selected" : ""}`}
                data-testid={`v8-channel-item-${ch.id}`}
              >
                {isRenaming ? (
                  <form
                    className="v8-chan-inline-form"
                    onSubmit={(e) => void handleRenameSubmit(e, ch.id)}
                  >
                    <input
                      type="text"
                      className="v8-ir-input"
                      aria-label="チャンネル名を変更"
                      maxLength={128}
                      autoFocus
                      value={renameDraft}
                      data-testid={`v8-rename-channel-input-${ch.id}`}
                      onCompositionStart={() => {
                        renameComposingRef.current = true;
                      }}
                      onCompositionEnd={() => {
                        renameComposingRef.current = false;
                      }}
                      onKeyDown={(e) => {
                        if (
                          e.key === "Enter" &&
                          (renameComposingRef.current || e.nativeEvent.isComposing || e.keyCode === 229)
                        ) {
                          e.preventDefault();
                        } else if (e.key === "Escape") {
                          e.preventDefault();
                          setRenamingId(null);
                          setRenameDraft("");
                        }
                      }}
                      onChange={(e) => setRenameDraft(e.target.value)}
                    />
                    <div className="v8-inline-form-actions">
                      <button
                        type="submit"
                        className="v8-pill-btn on"
                        disabled={renamingBusy || !renameDraft.trim()}
                        data-testid={`v8-rename-channel-save-${ch.id}`}
                      >
                        保存
                      </button>
                      <button
                        type="button"
                        className="v8-pill-btn"
                        disabled={renamingBusy}
                        data-testid={`v8-rename-channel-cancel-${ch.id}`}
                        onClick={() => {
                          setRenamingId(null);
                          setRenameDraft("");
                        }}
                      >
                        キャンセル
                      </button>
                    </div>
                  </form>
                ) : (
                  <div className="v8-chan-row-wrap">
                    <button
                      type="button"
                      className={`v8-chan-row ${selected ? "selected" : ""}`}
                      data-testid={`v8-channel-${ch.id}`}
                      aria-current={selected ? "page" : undefined}
                      onClick={() => {
                        onSelectChannel(ch.id);
                        if (mobileOpen) {
                          onCloseMobileDrawer();
                        }
                      }}
                    >
                      <div className="v8-chan-row-main">
                        <span className="v8-chan-name-text">
                          # {isDefault && !ch.name ? "メイン" : ch.name}
                        </span>
                        {isDefault && (
                          <span
                            className="v8-chan-default-badge"
                            data-testid={`v8-channel-default-badge-${ch.id}`}
                          >
                            {ch.name === "メイン" ? "既定" : "# メイン"}
                          </span>
                        )}
                      </div>
                      {hasOrigin && (
                        <div
                          className="v8-chan-origin"
                          data-testid={`v8-channel-origin-${ch.id}`}
                        >
                          {originChannel
                            ? `↳ #${originChannel.name} から分岐`
                            : "↳ メッセージから分岐"}
                        </div>
                      )}
                    </button>

                    {!isDefault && (
                      <button
                        type="button"
                        className="v8-icon-btn v8-chan-rename-btn"
                        title="チャンネル名を変更"
                        aria-label={`${ch.name} の名前を変更`}
                        data-testid={`v8-rename-channel-btn-${ch.id}`}
                        onClick={(e) => {
                          e.stopPropagation();
                          setErrorMsg(null);
                          setRenamingId(ch.id);
                          setRenameDraft(ch.name);
                        }}
                      >
                        ✎
                      </button>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>
    </nav>
  );
}
