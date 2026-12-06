import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import SafeMarkdown from "../components/SafeMarkdown";
import SurfaceRenderer from "../ui-engine/SurfaceRenderer";
import type { MessageFeedProps } from "./componentContracts";
import type { UiProposalDto } from "./contracts";

function extractCodeBlocks(text: string): string[] {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: string[] = [];
  let i = 0;
  while (i < lines.length && blocks.length < 32) {
    if (lines[i].trimStart().startsWith("```")) {
      const buf: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trimStart().startsWith("```")) {
        buf.push(lines[i]);
        i += 1;
      }
      blocks.push(buf.join("\n"));
    }
    i += 1;
  }
  return blocks;
}

function getDateKey(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function formatDateLabel(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString("ja-JP", {
    year: "numeric",
    month: "long",
    day: "numeric",
    weekday: "short",
  });
}

function formatTimeLabel(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" });
}

function proposalDescription(proposal: UiProposalDto): string | null {
  const raw = proposal.payload?.description ?? proposal.payload?.summary;
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
}

function proposalSuggestedChannels(proposal: UiProposalDto): string[] {
  const raw = proposal.payload?.channels;
  if (!Array.isArray(raw)) return [];
  return raw
    .map((item) => (typeof item === "string" ? item.trim() : ""))
    .filter(Boolean)
    .slice(0, 12);
}

async function copyTextSafely(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fallback below
    }
  }
  if (typeof document !== "undefined") {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "true");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch {
      return false;
    }
  }
  return false;
}

export default function MessageFeed({
  mode,
  title,
  messages,
  loading,
  proposals,
  onBranchThread,
  onBranchChannel,
  onSaveToNote,
  onProposeSpace,
  onAcceptProposal,
  onDismissProposal,
  onActionIntent,
  onOpenArtifact,
  onOpenTaskExecution,
}: MessageFeedProps) {
  const feedRef = useRef<HTMLDivElement | null>(null);
  const isNearBottomRef = useRef(true);
  const prevScrollHeightRef = useRef(0);
  const prevFirstIdRef = useRef<string | null>(null);
  const prevLastIdRef = useRef<string | null>(null);
  const prevLenRef = useRef(0);

  const [showJumpButton, setShowJumpButton] = useState(false);
  const [copiedCodeKey, setCopiedCodeKey] = useState<string | null>(null);
  const [copyErrorKey, setCopyErrorKey] = useState<string | null>(null);
  const [busyProposals, setBusyProposals] = useState<Record<string, boolean>>({});
  const [proposalErrors, setProposalErrors] = useState<Record<string, string>>({});
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  useLayoutEffect(() => {
    const el = feedRef.current;
    const firstId = messages[0]?.id ?? null;
    const lastId = messages[messages.length - 1]?.id ?? null;

    if (!el) {
      prevFirstIdRef.current = firstId;
      prevLastIdRef.current = lastId;
      prevLenRef.current = messages.length;
      return;
    }

    const switchedScope =
      prevLenRef.current > 0 &&
      messages.length > 0 &&
      prevFirstIdRef.current !== firstId &&
      prevLastIdRef.current !== lastId;

    if (messages.length === 0) {
      isNearBottomRef.current = true;
      setShowJumpButton(false);
    } else if (prevLenRef.current === 0 || switchedScope) {
      el.scrollTop = el.scrollHeight;
      isNearBottomRef.current = true;
      setShowJumpButton(false);
    } else if (
      prevFirstIdRef.current !== firstId &&
      prevLastIdRef.current === lastId &&
      !isNearBottomRef.current
    ) {
      const delta = el.scrollHeight - prevScrollHeightRef.current;
      if (delta > 0) {
        el.scrollTop += delta;
      }
    } else if (messages.length !== prevLenRef.current || prevLastIdRef.current !== lastId) {
      if (isNearBottomRef.current) {
        el.scrollTop = el.scrollHeight;
        setShowJumpButton(false);
      } else {
        setShowJumpButton(true);
      }
    }

    prevScrollHeightRef.current = el.scrollHeight;
    prevFirstIdRef.current = firstId;
    prevLastIdRef.current = lastId;
    prevLenRef.current = messages.length;
  }, [messages, title]);

  const handleScroll = () => {
    const el = feedRef.current;
    if (!el) return;
    prevScrollHeightRef.current = el.scrollHeight;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const nearBottom = distFromBottom <= 64;
    isNearBottomRef.current = nearBottom;
    setShowJumpButton(!nearBottom && messages.length > 0);
  };

  const scrollToLatest = () => {
    const el = feedRef.current;
    if (!el) return;
    const reduceMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    el.scrollTo({
      top: el.scrollHeight,
      behavior: reduceMotion ? "auto" : "smooth",
    });
    isNearBottomRef.current = true;
    setShowJumpButton(false);
  };

  const handleCopyCode = async (key: string, code: string) => {
    const ok = await copyTextSafely(code);
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    if (ok) {
      setCopyErrorKey(null);
      setCopiedCodeKey(key);
    } else {
      setCopiedCodeKey(null);
      setCopyErrorKey(key);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedCodeKey(null);
      setCopyErrorKey(null);
    }, 2200);
  };

  const handleProposalAction = async (
    proposalId: string,
    kind: "accept" | "dismiss",
  ) => {
    if (busyProposals[proposalId]) return;
    setBusyProposals((prev) => ({ ...prev, [proposalId]: true }));
    setProposalErrors((prev) => {
      const next = { ...prev };
      delete next[proposalId];
      return next;
    });
    try {
      if (kind === "accept") {
        await onAcceptProposal(proposalId);
      } else {
        await onDismissProposal(proposalId);
      }
    } catch (err) {
      setProposalErrors((prev) => ({
        ...prev,
        [proposalId]: err instanceof Error ? err.message : "提案の処理に失敗しました",
      }));
    } finally {
      setBusyProposals((prev) => ({ ...prev, [proposalId]: false }));
    }
  };

  const codeBlocksByMsgId = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const msg of messages) {
      if (msg.content.includes("```")) {
        const blocks = extractCodeBlocks(msg.content);
        if (blocks.length > 0) map.set(msg.id, blocks);
      }
    }
    return map;
  }, [messages]);

  return (
    <div className="v8-feed-container">
      <div
        ref={feedRef}
        className="v8-feed"
        data-testid="v8-feed"
        onScroll={handleScroll}
      >
        <div className="v8-feed-inner v8-feed-inner-800">
          {loading && (
            <div className="v8-feed-loading" role="status" data-testid="v8-feed-loading">
              メッセージを読み込み中...
            </div>
          )}

          {mode === "home_empty" && messages.length === 0 && !loading && (
            <section className="v8-welcome-hero" data-testid="v8-welcome-hero">
              <h1>新しい会話を始める</h1>
              <p className="v8-welcome-sub">
                1話題 = 1チャット でシンプルに整理できます。会話が育ったらメッセージからスレッド分岐・チャンネル分岐・スペース整理提案へ進められます。
              </p>
            </section>
          )}

          {mode !== "home_empty" && messages.length === 0 && !loading && (
            <div className="v8-empty-state" data-testid="v8-feed-empty">
              {title} にまだメッセージはありません。下の入力欄から送信できます。
            </div>
          )}

          {messages.length > 0 && (
            <div className="v8-messages" data-testid="v8-messages">
              {messages.map((msg, idx) => {
                const dateKey = getDateKey(msg.createdAt);
                const prevDateKey = idx > 0 ? getDateKey(messages[idx - 1].createdAt) : null;
                const showDateSeparator = idx === 0 || dateKey !== prevDateKey;
                const isAssistant = msg.role === "assistant";
                const isSystem = msg.role === "system";
                const authorName = isAssistant ? "AI" : isSystem ? "システム" : "あなた";
                const avatarGlyph = isAssistant ? "AI" : isSystem ? "SYS" : "あ";
                const codeBlocks = codeBlocksByMsgId.get(msg.id) ?? [];

                return (
                  <Fragment key={msg.id}>
                    {showDateSeparator && (
                      <div
                        className="v8-date-separator"
                        role="separator"
                        data-testid="v8-date-separator"
                      >
                        <span>{formatDateLabel(msg.createdAt)}</span>
                      </div>
                    )}

                    <article
                      className={`v8-msg ${isAssistant ? "is-assistant" : isSystem ? "is-system" : "is-user"}`}
                      data-testid={`v8-msg-${msg.id}`}
                    >
                      <div
                        className={`v8-avatar ${isAssistant ? "ai" : isSystem ? "system" : ""}`}
                        aria-hidden="true"
                      >
                        {avatarGlyph}
                      </div>

                      <div className="v8-msg-body">
                        <div className="v8-msg-head-row">
                          <div className="v8-msg-author">
                            <span>{authorName}</span>
                            {isAssistant && <span className="v8-bot-tag">APP</span>}
                            <time dateTime={msg.createdAt}>{formatTimeLabel(msg.createdAt)}</time>
                          </div>

                          <div
                            className="v8-msg-toolbar"
                            role="toolbar"
                            aria-label="メッセージ操作"
                            data-testid={`v8-msg-toolbar-${msg.id}`}
                          >
                            <button
                              type="button"
                              className="v8-msg-action-btn"
                              data-testid={`v8-msg-branch-thread-${msg.id}`}
                              onClick={() => onBranchThread(msg)}
                            >
                              スレッド分岐
                            </button>
                            {onBranchChannel && (
                              <button
                                type="button"
                                className="v8-msg-action-btn"
                                data-testid={`v8-msg-branch-channel-${msg.id}`}
                                onClick={() => onBranchChannel(msg)}
                              >
                                チャンネル分岐
                              </button>
                            )}
                            <button
                              type="button"
                              className="v8-msg-action-btn"
                              data-testid={`v8-msg-save-note-${msg.id}`}
                              onClick={() => onSaveToNote(msg)}
                            >
                              メモへ保存
                            </button>
                            {onProposeSpace && (
                              <button
                                type="button"
                                className="v8-msg-action-btn"
                                data-testid={`v8-msg-propose-space-${msg.id}`}
                                onClick={() => onProposeSpace(msg)}
                              >
                                スペース整理提案
                              </button>
                            )}
                          </div>
                        </div>

                        <SafeMarkdown text={msg.content} testId={`v8-msg-md-${msg.id}`} />

                        {codeBlocks.length > 0 && (
                          <div className="v8-msg-code-actions" data-testid={`v8-msg-code-actions-${msg.id}`}>
                            {codeBlocks.map((code, cIdx) => {
                              const key = `${msg.id}:${cIdx}`;
                              const copied = copiedCodeKey === key;
                              const failed = copyErrorKey === key;
                              return (
                                <button
                                  key={key}
                                  type="button"
                                  className={`v8-code-copy-btn ${copied ? "copied" : ""}`}
                                  data-testid={`v8-copy-code-${msg.id}-${cIdx}`}
                                  onClick={() => void handleCopyCode(key, code)}
                                >
                                  {copied
                                    ? "コピーしました ✓"
                                    : failed
                                      ? "コピー失敗"
                                      : codeBlocks.length === 1
                                        ? "コードをコピー"
                                        : `コード #${cIdx + 1} をコピー`}
                                </button>
                              );
                            })}
                          </div>
                        )}

                        {(msg.taskId || (msg.artifactIds && msg.artifactIds.length > 0)) && (
                          <div className="v8-msg-chips">
                            {msg.taskId && (
                              <button
                                type="button"
                                className="v8-task-badge"
                                data-testid={`v8-msg-task-${msg.taskId}`}
                                onClick={() => onOpenTaskExecution(msg.taskId!)}
                              >
                                ⚙ 実行詳細: {msg.taskId.slice(0, 8)}
                              </button>
                            )}
                            {msg.artifactIds?.map((artId) => (
                              <button
                                key={artId}
                                type="button"
                                className="v8-artifact-pill"
                                data-testid={`v8-msg-artifact-${artId}`}
                                onClick={() => onOpenArtifact(artId)}
                              >
                                📎 Artifact: {artId.slice(0, 8)}
                              </button>
                            ))}
                          </div>
                        )}

                        {msg.uiSurface && (
                          <div
                            className="v8-msg-surface"
                            data-testid={`v8-msg-surface-${msg.id}`}
                          >
                            <SurfaceRenderer
                              rawSurface={msg.uiSurface}
                              onActionIntent={onActionIntent}
                              testId={`v8-surface-msg-${msg.id}`}
                            />
                          </div>
                        )}
                      </div>
                    </article>
                  </Fragment>
                );
              })}
            </div>
          )}

          {proposals.length > 0 && (
            <section
              className="v8-proposals"
              aria-label="スペース整理提案"
              data-testid="v8-proposals"
            >
              {proposals.map((proposal) => {
                const isBusy = Boolean(busyProposals[proposal.id]);
                const isPending = proposal.status === "pending";
                const desc = proposalDescription(proposal);
                const suggestedChannels = proposalSuggestedChannels(proposal);
                const errText = proposalErrors[proposal.id];

                return (
                  <div
                    key={proposal.id}
                    className={`v8-proposal-card status-${proposal.status}`}
                    data-testid={`v8-proposal-${proposal.id}`}
                  >
                    <div className="v8-proposal-head">
                      <strong>{proposal.title}</strong>
                      <span
                        className={`v8-ir-badge ${
                          proposal.status === "accepted"
                            ? "v8-ir-badge-success"
                            : proposal.status === "dismissed"
                              ? "v8-ir-badge-neutral"
                              : "v8-ir-badge-info"
                        }`}
                        data-testid={`v8-proposal-status-${proposal.id}`}
                      >
                        {proposal.status === "accepted"
                          ? "accepted (作成済み)"
                          : proposal.status === "dismissed"
                            ? "dismissed (見送り)"
                            : "pending (提案中)"}
                      </span>
                    </div>

                    {desc && <p className="v8-proposal-desc">{desc}</p>}

                    {suggestedChannels.length > 0 && (
                      <div className="v8-proposal-channels">
                        {suggestedChannels.map((chName) => (
                          <span key={chName} className="v8-proposal-ch-chip">
                            # {chName}
                          </span>
                        ))}
                      </div>
                    )}

                    {errText && (
                      <div className="v8-inline-error" role="alert">
                        {errText}
                      </div>
                    )}

                    <div className="v8-proposal-actions">
                      <button
                        type="button"
                        className="v8-send-btn"
                        disabled={isBusy || !isPending}
                        data-testid={`v8-proposal-accept-${proposal.id}`}
                        onClick={() => void handleProposalAction(proposal.id, "accept")}
                      >
                        {isBusy
                          ? "処理中..."
                          : proposal.status === "accepted"
                            ? "承認済み"
                            : "スペースを作成"}
                      </button>
                      <button
                        type="button"
                        className="v8-pill-btn"
                        disabled={isBusy || !isPending}
                        data-testid={`v8-proposal-dismiss-${proposal.id}`}
                        onClick={() => void handleProposalAction(proposal.id, "dismiss")}
                      >
                        {proposal.status === "dismissed" ? "見送り済み" : "見送る"}
                      </button>
                    </div>
                  </div>
                );
              })}
            </section>
          )}
        </div>
      </div>

      {showJumpButton && (
        <button
          type="button"
          className="v8-jump-latest-btn"
          data-testid="v8-jump-latest"
          onClick={scrollToLatest}
        >
          ↓ 最新へ
        </button>
      )}
    </div>
  );
}
