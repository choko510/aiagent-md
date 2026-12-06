import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import type { HomeFlyoutProps } from "./componentContracts";
import type { UiChatDto } from "./contracts";

export default function HomeFlyout({
  open,
  pinned,
  chats,
  activeChatId,
  searchQuery,
  includeArchived,
  onSearchQueryChange,
  onToggleIncludeArchived,
  onSelectChat,
  onNewChat,
  onRenameChat,
  onTogglePinChat,
  onToggleArchiveChat,
  onDeleteChat,
  onClose,
  onPointerEnterPanel,
  onPointerLeavePanel,
}: HomeFlyoutProps) {
  const [menuChatId, setMenuChatId] = useState<string | null>(null);
  const [renamingChatId, setRenamingChatId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<UiChatDto | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [busyChatId, setBusyChatId] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const renameComposingRef = useRef(false);
  const panelRef = useRef<HTMLElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const visibleChats = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return [...chats]
      .filter((chat) => {
        if (!includeArchived && chat.archived) return false;
        if (!q) return true;
        return (
          chat.title.toLowerCase().includes(q) ||
          (chat.description ?? "").toLowerCase().includes(q)
        );
      })
      .sort((a, b) => {
        const pinDiff = Number(b.pinned) - Number(a.pinned);
        if (pinDiff !== 0) return pinDiff;
        const archDiff = Number(a.archived) - Number(b.archived);
        if (archDiff !== 0) return archDiff;
        return b.updatedAt.localeCompare(a.updatedAt);
      });
  }, [chats, includeArchived, searchQuery]);

  const restoreFocusToHomeRail = () => {
    const target =
      document.getElementById("v8-rail-home") ??
      document.querySelector<HTMLElement>('[data-testid="v8-rail-home"]');
    target?.focus();
  };

  useEffect(() => {
    if (open && (deleteTarget !== null || renamingChatId !== null)) {
      onPointerEnterPanel();
    }
  }, [open, deleteTarget, renamingChatId, onPointerEnterPanel]);

  useEffect(() => {
    if (!open) {
      setMenuChatId(null);
      setRenamingChatId(null);
      setDeleteTarget(null);
      setDeleteError(null);
      setErrorMsg(null);
      return;
    }

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const openDialogs = Array.from(
        document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"]'),
      );
      const hasOtherModal = openDialogs.some(
        (el) => el.dataset.testid !== "v8-delete-chat-dialog",
      );
      if (hasOtherModal) return;

      e.preventDefault();
      e.stopPropagation();
      if (deleteTarget) {
        if (!busyChatId) {
          setDeleteTarget(null);
          setDeleteError(null);
        }
        return;
      }
      if (renamingChatId) {
        setRenamingChatId(null);
        setRenameDraft("");
        return;
      }
      if (menuChatId) {
        const prevMenuId = menuChatId;
        setMenuChatId(null);
        const btn = document.querySelector<HTMLElement>(
          `[data-testid="v8-flyout-chat-menu-btn-${prevMenuId}"]`,
        );
        btn?.focus();
        return;
      }
      onClose(true);
      requestAnimationFrame(() => restoreFocusToHomeRail());
    };

    const onPointerDown = (e: MouseEvent) => {
      if (!menuChatId) return;
      const target = e.target as HTMLElement | null;
      if (target && !target.closest("[data-v8-chat-menu-root]")) {
        setMenuChatId(null);
      }
    };

    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("mousedown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("mousedown", onPointerDown);
    };
  }, [open, deleteTarget, busyChatId, renamingChatId, menuChatId, onClose]);

  const handleRenameSubmit = async (e: FormEvent, chat: UiChatDto) => {
    e.preventDefault();
    const nextTitle = renameDraft.trim();
    if (!nextTitle || busyChatId) return;
    setBusyChatId(chat.id);
    setErrorMsg(null);
    try {
      await onRenameChat(chat.id, nextTitle);
      setRenamingChatId(null);
      setRenameDraft("");
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "名前の変更に失敗しました");
    } finally {
      setBusyChatId(null);
    }
  };

  const handlePinToggle = async (chat: UiChatDto) => {
    setMenuChatId(null);
    setBusyChatId(chat.id);
    setErrorMsg(null);
    try {
      await onTogglePinChat(chat.id, !chat.pinned);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "ピン操作に失敗しました");
    } finally {
      setBusyChatId(null);
    }
  };

  const handleArchiveToggle = async (chat: UiChatDto) => {
    setMenuChatId(null);
    setBusyChatId(chat.id);
    setErrorMsg(null);
    try {
      await onToggleArchiveChat(chat.id, !chat.archived);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "アーカイブ操作に失敗しました");
    } finally {
      setBusyChatId(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget || busyChatId) return;
    const target = deleteTarget;
    setBusyChatId(target.id);
    setDeleteError(null);
    try {
      await onDeleteChat(target.id);
      setDeleteTarget(null);
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : "チャットの削除に失敗しました");
    } finally {
      setBusyChatId(null);
    }
  };

  return (
    <>
      <aside
        ref={panelRef}
        id="v8-home-flyout"
        className={`v8-home-flyout ${open ? "open" : ""} ${pinned ? "is-pinned" : ""}`}
        aria-label="ホーム会話履歴"
        aria-hidden={!open}
        inert={!open ? true : undefined}
        data-testid="v8-home-flyout"
        onMouseEnter={onPointerEnterPanel}
        onMouseLeave={() => {
          if (deleteTarget !== null || renamingChatId !== null || menuChatId !== null) return;
          onPointerLeavePanel();
        }}
      >
        <div className="v8-flyout-head">
          <div className="v8-flyout-title-group">
            <strong>ホーム会話</strong>
            {pinned && (
              <span className="v8-flyout-pin" data-testid="v8-flyout-pinned-indicator">
                固定中
              </span>
            )}
          </div>
          <button
            type="button"
            className="v8-icon-btn"
            data-testid="v8-flyout-close"
            aria-label="ホーム履歴を閉じる"
            onClick={() => {
              onClose(true);
              requestAnimationFrame(() => restoreFocusToHomeRail());
            }}
          >
            ✕
          </button>
        </div>

        <div className="v8-flyout-toolbar">
          <button
            type="button"
            className="v8-flyout-new-btn"
            data-testid="v8-new-chat"
            onClick={() => {
              setErrorMsg(null);
              onNewChat();
            }}
          >
            + 新規チャット
          </button>
          <button
            type="button"
            className={`v8-pill-btn ${includeArchived ? "on" : ""}`}
            data-testid="v8-flyout-archived-toggle"
            aria-pressed={includeArchived}
            onClick={onToggleIncludeArchived}
          >
            {includeArchived ? "アーカイブ表示中" : "アーカイブ表示"}
          </button>
        </div>

        <input
          ref={searchInputRef}
          type="search"
          className="v8-flyout-search"
          placeholder="会話を検索..."
          aria-label="ホーム会話を検索"
          data-testid="v8-flyout-search"
          value={searchQuery}
          onChange={(e) => onSearchQueryChange(e.target.value)}
        />

        {errorMsg && (
          <div className="v8-inline-error" role="alert" data-testid="v8-flyout-error">
            {errorMsg}
          </div>
        )}

        <div className="v8-flyout-list" role="list" data-testid="v8-flyout-list">
          {visibleChats.length === 0 ? (
            <div className="v8-empty-state" data-testid="v8-flyout-empty">
              該当するチャットはありません。
            </div>
          ) : (
            visibleChats.map((chat) => {
              const active = activeChatId === chat.id;
              const isBusy = busyChatId === chat.id;
              const isRenaming = renamingChatId === chat.id;
              const isMenuOpen = menuChatId === chat.id;

              return (
                <div
                  key={chat.id}
                  role="listitem"
                  className={`v8-flyout-item ${active ? "active" : ""} ${chat.archived ? "is-archived" : ""}`}
                  data-testid={`v8-flyout-item-${chat.id}`}
                >
                  {isRenaming ? (
                    <form
                      className="v8-flyout-rename-form"
                      onSubmit={(e) => void handleRenameSubmit(e, chat)}
                    >
                      <input
                        type="text"
                        className="v8-ir-input"
                        value={renameDraft}
                        maxLength={256}
                        autoFocus
                        aria-label="新しいチャット名"
                        data-testid={`v8-chat-rename-input-${chat.id}`}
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
                          }
                        }}
                        onChange={(e) => setRenameDraft(e.target.value)}
                      />
                      <div className="v8-inline-form-actions">
                        <button
                          type="submit"
                          className="v8-pill-btn on"
                          disabled={isBusy || !renameDraft.trim()}
                          data-testid={`v8-chat-rename-save-${chat.id}`}
                        >
                          保存
                        </button>
                        <button
                          type="button"
                          className="v8-pill-btn"
                          disabled={isBusy}
                          data-testid={`v8-chat-rename-cancel-${chat.id}`}
                          onClick={() => {
                            setRenamingChatId(null);
                            setRenameDraft("");
                          }}
                        >
                          キャンセル
                        </button>
                      </div>
                    </form>
                  ) : (
                    <>
                      <button
                        type="button"
                        className={`v8-flyout-row ${active ? "active" : ""}`}
                        data-testid={`v8-flyout-chat-${chat.id}`}
                        aria-current={active ? "page" : undefined}
                        onClick={() => onSelectChat(chat.id)}
                      >
                        <span className="v8-flyout-chat-title">
                          {chat.icon ? <span className="v8-flyout-chat-icon">{chat.icon}</span> : null}
                          <span className="v8-truncate">{chat.title}</span>
                        </span>
                        <span className="v8-flyout-badges">
                          {chat.pinned && (
                            <span className="v8-flyout-pin" data-testid={`v8-flyout-pin-${chat.id}`}>
                              PIN
                            </span>
                          )}
                          {chat.archived && (
                            <span className="v8-flyout-arch" data-testid={`v8-flyout-arch-${chat.id}`}>
                              アーカイブ
                            </span>
                          )}
                        </span>
                      </button>

                      <div className="v8-flyout-menu-wrap" data-v8-chat-menu-root="true">
                        <button
                          type="button"
                          className="v8-icon-btn v8-flyout-more-btn"
                          disabled={isBusy}
                          aria-haspopup="menu"
                          aria-expanded={isMenuOpen}
                          aria-label={`${chat.title} のメニュー`}
                          data-testid={`v8-flyout-chat-menu-btn-${chat.id}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            setMenuChatId((prev) => (prev === chat.id ? null : chat.id));
                          }}
                        >
                          ⋯
                        </button>

                        {isMenuOpen && (
                          <div
                            className="v8-menu v8-flyout-action-menu"
                            role="menu"
                            aria-label={`${chat.title} の操作`}
                            data-testid={`v8-flyout-chat-menu-${chat.id}`}
                          >
                            <button
                              type="button"
                              role="menuitem"
                              className="v8-menu-item"
                              data-testid={`v8-chat-pin-${chat.id}`}
                              onClick={() => void handlePinToggle(chat)}
                            >
                              {chat.pinned ? "ピン解除" : "ピン留め"}
                            </button>
                            <button
                              type="button"
                              role="menuitem"
                              className="v8-menu-item"
                              data-testid={`v8-chat-rename-${chat.id}`}
                              onClick={() => {
                                setMenuChatId(null);
                                setRenamingChatId(chat.id);
                                setRenameDraft(chat.title);
                              }}
                            >
                              名前変更
                            </button>
                            <button
                              type="button"
                              role="menuitem"
                              className="v8-menu-item"
                              data-testid={`v8-chat-archive-${chat.id}`}
                              onClick={() => void handleArchiveToggle(chat)}
                            >
                              {chat.archived ? "アーカイブ解除" : "アーカイブ"}
                            </button>
                            <button
                              type="button"
                              role="menuitem"
                              className="v8-menu-item is-danger"
                              data-testid={`v8-chat-delete-${chat.id}`}
                              onClick={() => {
                                setMenuChatId(null);
                                setDeleteError(null);
                                setDeleteTarget(chat);
                              }}
                            >
                              削除
                            </button>
                          </div>
                        )}
                      </div>
                    </>
                  )}
                </div>
              );
            })
          )}
        </div>
      </aside>

      {deleteTarget && (
        <div
          className="v8-dialog-backdrop"
          onMouseEnter={onPointerEnterPanel}
          onClick={() => {
            if (!busyChatId) {
              setDeleteTarget(null);
              setDeleteError(null);
            }
          }}
        >
          <div
            className="v8-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="v8-delete-chat-title"
            data-testid="v8-delete-chat-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="v8-dialog-head">
              <h2 id="v8-delete-chat-title">チャットを削除しますか？</h2>
              <button
                type="button"
                className="v8-icon-btn"
                aria-label="削除確認を閉じる"
                disabled={Boolean(busyChatId)}
                onClick={() => {
                  setDeleteTarget(null);
                  setDeleteError(null);
                }}
              >
                ✕
              </button>
            </div>
            <p className="v8-dialog-desc">
              「{deleteTarget.title}」を個人チャット一覧から削除します。関連するタスク履歴や証跡は保持されます。
            </p>
            {deleteError && (
              <div className="v8-inline-error" role="alert" data-testid="v8-delete-chat-error">
                {deleteError}
              </div>
            )}
            <div className="v8-dialog-foot">
              <button
                type="button"
                className="v8-pill-btn"
                disabled={Boolean(busyChatId)}
                data-testid="v8-delete-chat-cancel"
                onClick={() => {
                  setDeleteTarget(null);
                  setDeleteError(null);
                }}
              >
                キャンセル
              </button>
              <button
                type="button"
                className="v8-protected-control v8-protected-stop"
                disabled={Boolean(busyChatId)}
                data-testid="v8-delete-chat-confirm"
                onClick={() => void handleConfirmDelete()}
              >
                {busyChatId ? "削除中..." : "削除する"}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
