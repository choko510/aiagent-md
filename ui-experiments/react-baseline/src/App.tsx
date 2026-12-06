import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  ChatMessage,
  RunProjection,
  SpaceItem,
  createSeedState,
  generateMessages,
} from './fixture';
import { MarkdownBody } from './MarkdownBody';
import { CoalescedStreamQueue, MessageVirtualizer } from './virtualizer';

type RightTab = 'threads' | 'notes' | 'artifacts' | 'runs';
type ActivityFilter = 'all' | 'running' | 'watch' | 'approval' | 'done';

declare global {
  interface Window {
    __v8Bench?: {
      loadFixture: (count: number) => void;
      startStream: () => void;
      stopStream: () => void;
      getStreamStats: () => {
        maxObservedLen: number;
        totalPushed: number;
        totalCoalesced: number;
        totalEvicted: number;
      };
      getScrollContainer: () => HTMLDivElement | null;
      getTotalHeight: () => number;
    };
  }
}

export function App() {
  const initial = useMemo(() => {
    const params = new URLSearchParams(window.location.search);
    const fix = params.get('fixture');
    const seed = createSeedState();
    if (fix === '100' || fix === '10k' || fix === '10000') {
      const cnt = fix === '100' ? 100 : 10000;
      const home = seed.spaces[0];
      home.channels[0].messages = generateMessages(cnt);
    }
    return seed;
  }, []);

  const [spaces, setSpaces] = useState<SpaceItem[]>(initial.spaces);
  const [runs, setRuns] = useState<RunProjection[]>(initial.runs);
  const [artifacts] = useState(initial.artifacts);
  const [activeSpaceId, setActiveSpaceId] = useState('home');
  const [activeChannelId, setActiveChannelId] = useState('chat-ui');
  const [light, setLight] = useState(false);
  const [panelOpen, setPanelOpen] = useState(false);
  const [rightTab, setRightTab] = useState<RightTab>('threads');
  const [activityOpen, setActivityOpen] = useState(false);
  const [activityFilter, setActivityFilter] = useState<ActivityFilter>('all');
  const [approvalModal, setApprovalModal] = useState<{ runId: string; approve: boolean } | null>(null);
  const [composerText, setComposerText] = useState('');
  const [isComposing, setIsComposing] = useState(false);

  // Home flyout hover state (200ms open / 180ms grace)
  const [flyOpen, setFlyOpen] = useState(false);
  const [flyPinned, setFlyPinned] = useState(false);
  const [flySearch, setFlySearch] = useState('');
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const flyHoverRef = useRef(false);
  const homeHoverRef = useRef(false);

  // Virtualization + streaming queue
  const feedRef = useRef<HTMLDivElement | null>(null);
  const virtRef = useRef(new MessageVirtualizer());
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportH, setViewportH] = useState(640);
  const [, setTick] = useState(0);

  const streamQueueRef = useRef(new CoalescedStreamQueue());
  const [streamActive, setStreamActive] = useState(false);
  const streamTimerRef = useRef<number | null>(null);
  const rafDrainRef = useRef<number | null>(null);

  useEffect(() => {
    document.body.classList.toggle('light', light);
  }, [light]);

  const activeSpace = spaces.find((s) => s.id === activeSpaceId) ?? spaces[0];
  const activeChannel =
    activeChannelId === 'main'
      ? null
      : activeSpace.channels.find((c) => c.id === activeChannelId) ?? null;

  const messages: ChatMessage[] = activeChannel
    ? activeChannel.messages
    : activeSpace.messages;

  const contentW = activeSpaceId === 'home' ? 760 : 940;
  virtRef.current.sync(messages, contentW);
  const [vStart, vEnd] = virtRef.current.visibleRange(scrollTop, viewportH, 4);

  const loadFixture = (count: number) => {
    const generated = generateMessages(count);
    virtRef.current = new MessageVirtualizer();
    setSpaces((prev) =>
      prev.map((sp) => {
        if (sp.id !== activeSpaceId) return sp;
        if (activeChannelId === 'main') return { ...sp, messages: generated };
        return {
          ...sp,
          channels: sp.channels.map((c) =>
            c.id === activeChannelId ? { ...c, messages: generated } : c,
          ),
        };
      }),
    );
    setScrollTop(0);
    if (feedRef.current) feedRef.current.scrollTop = 0;
  };

  const drainStreamQueue = () => {
    const drained = streamQueueRef.current.drainAll();
    if (drained.length === 0) return;
    setSpaces((prev) =>
      prev.map((sp) => {
        if (sp.id !== activeSpaceId) return sp;
        const apply = (msgs: ChatMessage[]) => {
          const next = msgs.slice();
          for (const d of drained) {
            const idx = next.findIndex((m) => m.id === d.messageId);
            if (idx >= 0) {
              next[idx] = {
                ...next[idx],
                text: next[idx].text + d.textDelta,
                revision: next[idx].revision + 1,
              };
            } else {
              next.push({
                id: d.messageId,
                who: 'ai',
                text: d.textDelta,
                time: 'now',
                revision: 0,
              });
            }
          }
          return next;
        };
        if (activeChannelId === 'main') return { ...sp, messages: apply(sp.messages) };
        return {
          ...sp,
          channels: sp.channels.map((c) =>
            c.id === activeChannelId ? { ...c, messages: apply(c.messages) } : c,
          ),
        };
      }),
    );
  };

  const startStream = () => {
    if (streamTimerRef.current !== null) return;
    const msgId = `stream-${Date.now()}`;
    const tokens = [
      'トークン更新 ',
      '日本語CJK描画 ',
      '`coalesce<=32` ',
      'event-driven ',
      'scroll-anchor ',
      '安全境界確認。\n',
    ];
    let seq = 0;
    streamQueueRef.current.push({
      messageId: msgId,
      textDelta: '## 50 updates/s ストリーミング受信中\n',
      seq: seq++,
    });
    setStreamActive(true);

    streamTimerRef.current = window.setInterval(() => {
      streamQueueRef.current.push({
        messageId: msgId,
        textDelta: tokens[seq % tokens.length],
        seq: seq++,
      });
      if (rafDrainRef.current === null) {
        rafDrainRef.current = window.requestAnimationFrame(() => {
          rafDrainRef.current = null;
          drainStreamQueue();
        });
      }
    }, 20);
  };

  const stopStream = () => {
    if (streamTimerRef.current !== null) {
      window.clearInterval(streamTimerRef.current);
      streamTimerRef.current = null;
    }
    if (rafDrainRef.current !== null) {
      window.cancelAnimationFrame(rafDrainRef.current);
      rafDrainRef.current = null;
    }
    drainStreamQueue();
    setStreamActive(false);
  };

  const benchActionsRef = useRef({
    loadFixture: (_count: number) => {},
    startStream: () => {},
    stopStream: () => {},
  });
  benchActionsRef.current = { loadFixture, startStream, stopStream };

  useEffect(() => {
    window.__v8Bench = {
      loadFixture: (n: number) => benchActionsRef.current.loadFixture(n),
      startStream: () => benchActionsRef.current.startStream(),
      stopStream: () => benchActionsRef.current.stopStream(),
      getStreamStats: () => ({
        maxObservedLen: streamQueueRef.current.maxObservedLen,
        totalPushed: streamQueueRef.current.totalPushed,
        totalCoalesced: streamQueueRef.current.totalCoalesced,
        totalEvicted: streamQueueRef.current.totalEvicted,
      }),
      getScrollContainer: () => feedRef.current,
      getTotalHeight: () => virtRef.current.totalHeight,
    };
    return () => {
      if (streamTimerRef.current !== null) {
        window.clearInterval(streamTimerRef.current);
        streamTimerRef.current = null;
      }
      if (rafDrainRef.current !== null) {
        window.cancelAnimationFrame(rafDrainRef.current);
        rafDrainRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    const onResize = () => {
      if (feedRef.current) setViewportH(feedRef.current.clientHeight);
    };
    onResize();
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setFlyOpen(false);
        setFlyPinned(false);
        setActivityOpen(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const scheduleFlyOpen = () => {
    if (closeTimerRef.current) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    if (!flyOpen && !openTimerRef.current) {
      openTimerRef.current = window.setTimeout(() => {
        openTimerRef.current = null;
        if (homeHoverRef.current) setFlyOpen(true);
      }, 200);
    }
  };

  const scheduleFlyClose = () => {
    if (openTimerRef.current) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (!flyPinned && !closeTimerRef.current) {
      closeTimerRef.current = window.setTimeout(() => {
        closeTimerRef.current = null;
        if (!homeHoverRef.current && !flyHoverRef.current) {
          setFlyOpen(false);
        }
      }, 180);
    }
  };

  const sendMessage = () => {
    const text = composerText.trim();
    if (!text) return;
    setComposerText('');
    const uMsg: ChatMessage = { id: `u-${Date.now()}`, who: 'you', text, time: 'now', revision: 0 };
    const aMsg: ChatMessage = {
      id: `a-${Date.now() + 1}`,
      who: 'ai',
      text: '（モック応答）内容を受け取りました。',
      time: 'now',
      revision: 0,
    };
    setSpaces((prev) =>
      prev.map((sp) => {
        if (sp.id !== activeSpaceId) return sp;
        if (activeChannelId === 'main') return { ...sp, messages: [...sp.messages, uMsg, aMsg] };
        return {
          ...sp,
          channels: sp.channels.map((c) =>
            c.id === activeChannelId ? { ...c, messages: [...c.messages, uMsg, aMsg] } : c,
          ),
        };
      }),
    );
  };

  const pendingTotal = runs.filter((r) => r.status === 'approval').length;
  const appClass = [
    activeSpaceId === 'home' ? 'personal' : 'server',
    panelOpen ? '' : 'closed',
  ]
    .filter(Boolean)
    .join(' ');

  const topSpacer = virtRef.current.offsets[vStart] ?? 0;
  const endY = virtRef.current.offsets[vEnd] ?? virtRef.current.totalHeight;
  const bottomSpacer = Math.max(0, virtRef.current.totalHeight - endY);

  return (
    <div id="app" className={appClass}>
      <nav className="rail" aria-label="スペース">
        <button
          className={`space home ${activeSpaceId === 'home' && !activityOpen ? 'active' : ''}`}
          onMouseEnter={() => {
            homeHoverRef.current = true;
            scheduleFlyOpen();
          }}
          onMouseLeave={() => {
            homeHoverRef.current = false;
            scheduleFlyClose();
          }}
          onClick={() => {
            setActivityOpen(false);
            if (activeSpaceId !== 'home') {
              setActiveSpaceId('home');
              setActiveChannelId('chat-ui');
              setPanelOpen(false);
            } else {
              setFlyOpen((o) => !o || !flyPinned);
              setFlyPinned((p) => !p);
            }
          }}
        >
          H
        </button>

        <button
          className={`space ${activityOpen ? 'active' : ''}`}
          onClick={() => setActivityOpen((o) => !o)}
          title="アクティビティ"
        >
          ACT
          {pendingTotal > 0 && <span className="notification">{pendingTotal}</span>}
        </button>

        <hr />

        {spaces
          .filter((s) => s.id !== 'home')
          .map((sp) => {
            const pCount = runs.filter((r) => r.space === sp.id && r.status === 'approval').length;
            return (
              <button
                key={sp.id}
                className={`space ${sp.id === 'trip' ? 'travel' : ''} ${
                  activeSpaceId === sp.id && !activityOpen ? 'active' : ''
                }`}
                onClick={() => {
                  setActivityOpen(false);
                  setFlyOpen(false);
                  setActiveSpaceId(sp.id);
                  setActiveChannelId('main');
                }}
                title={sp.name}
              >
                {sp.icon === 'code' ? '</>' : '旅'}
                {pCount > 0 && <span className="notification">{pCount}</span>}
              </button>
            );
          })}

        <div className="spacer" />
        <button className="pillbtn" onClick={() => setLight((l) => !l)} title="テーマ切替">
          {light ? '☀' : '☾'}
        </button>
        <div className="profile">E</div>
      </nav>

      {activeSpaceId !== 'home' && (
        <nav className="channels" aria-label="チャンネル">
          <div className="chantop">
            <b>{activeSpace.name}</b>
          </div>
          <div className="chanbody">
            <div className="changroup">
              <span>テキストチャンネル</span>
            </div>
            <button
              className={`chanrow ${activeChannelId === 'main' ? 'selected' : ''}`}
              onClick={() => setActiveChannelId('main')}
            >
              # メインチャット
            </button>
            {activeSpace.channels.map((c) => (
              <button
                key={c.id}
                className={`chanrow ${activeChannelId === c.id ? 'selected' : ''}`}
                onClick={() => setActiveChannelId(c.id)}
              >
                # {c.name}
              </button>
            ))}
          </div>
        </nav>
      )}

      <main className="main">
        <header className="header">
          <div className="headglyph">{activeSpaceId === 'home' ? 'H' : '#'}</div>
          <div className="headtitle">
            <b>{activeChannel ? activeChannel.name : 'メインチャット'}</b>
            <small>
              {activeSpaceId === 'home' ? '個別チャット' : activeSpace.name} · {messages.length}件
            </small>
          </div>
          <button className="pillbtn" onClick={() => loadFixture(100)}>
            100件
          </button>
          <button className="pillbtn" onClick={() => loadFixture(10000)}>
            10k件
          </button>
          <button
            className={`pillbtn ${streamActive ? 'on' : ''}`}
            onClick={() => (streamActive ? stopStream() : startStream())}
          >
            {streamActive ? '■ Stream停止' : '▶ Stream 50/s'}
          </button>
          <button
            className={`pillbtn ${panelOpen ? 'on' : ''}`}
            onClick={() => setPanelOpen((p) => !p)}
          >
            ワークスペース
          </button>
        </header>

        <div
          className="feed"
          ref={feedRef}
          onScroll={(e) => {
            const el = e.currentTarget;
            setScrollTop(el.scrollTop);
            setViewportH(el.clientHeight);
          }}
        >
          <div className="feedinner">
            <div style={{ height: topSpacer }} />
            {messages.slice(vStart, vEnd).map((m, relIdx) => {
              const absIdx = vStart + relIdx;
              return (
                <article
                  key={m.id}
                  className="msg"
                  ref={(el) => {
                    if (el) {
                      const h = el.getBoundingClientRect().height;
                      if (h > 0) {
                        const prevTotal = virtRef.current.totalHeight;
                        virtRef.current.recordMeasured(absIdx, h);
                        if (Math.abs(virtRef.current.totalHeight - prevTotal) > 2) {
                          setTick((x) => x + 1);
                        }
                      }
                    }
                  }}
                >
                  <div className={`avatar ${m.who === 'ai' ? 'ai' : ''}`}>
                    {m.who === 'ai' ? '✦' : 'E'}
                  </div>
                  <div className="msgbody">
                    <div className="author">
                      {m.who === 'ai' ? 'aiagent' : 'あなた'}
                      {m.who === 'ai' && <span className="bot">AGENT</span>}
                      <time>{m.time}</time>
                    </div>
                    <MarkdownBody text={m.text} />
                  </div>
                </article>
              );
            })}
            <div style={{ height: bottomSpacer }} />
          </div>
        </div>

        <div className="composerwrap">
          <div className="composer">
            <textarea
              rows={2}
              value={composerText}
              placeholder="何でも聞いてください… (日本語IME対応)"
              onChange={(e) => setComposerText(e.target.value)}
              onCompositionStart={() => setIsComposing(true)}
              onCompositionEnd={() => setIsComposing(false)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && !isComposing) {
                  e.preventDefault();
                  sendMessage();
                }
              }}
            />
            <div className="composer-row">
              <span style={{ fontSize: 11, color: 'var(--muted)' }}>Auto</span>
              <button className="send" onClick={sendMessage}>
                送信 ↑
              </button>
            </div>
          </div>
          <div className="composemeta">
            <span>● ローカルモック (MOCK_PROJECTION) · AI未接続</span>
            <span>Enter 送信 · Shift + Enter 改行</span>
          </div>
        </div>
      </main>

      {panelOpen && (
        <aside className="side">
          <div className="sidetop">
            <strong>ワークスペース</strong>
            <button onClick={() => setPanelOpen(false)}>✕</button>
          </div>
          <div className="tabs">
            {(
              [
                ['threads', 'スレッド'],
                ['notes', 'メモ'],
                ['artifacts', '成果物'],
                ['runs', '実行'],
              ] as [RightTab, string][]
            ).map(([k, lbl]) => (
              <button
                key={k}
                className={rightTab === k ? 'active' : ''}
                onClick={() => setRightTab(k)}
              >
                {lbl}
              </button>
            ))}
          </div>
          <div className="sidecontent">
            {rightTab === 'threads' &&
              (activeSpace.threads.map((th) => (
                <div key={th.id} className="runrow">
                  <b>⑂ {th.name}</b>
                  <small>{th.messages.length}件の会話</small>
                </div>
              )) || null)}
            {rightTab === 'notes' &&
              activeSpace.notes.map((n, i) => (
                <div key={i} className="runrow">
                  <b>{n.title}</b>
                  <div>{n.text}</div>
                </div>
              ))}
            {rightTab === 'artifacts' &&
              artifacts.map((a) => (
                <div key={a.id} className="runrow">
                  <b>{a.name}</b>
                  <small>{a.kind}</small>
                </div>
              ))}
            {rightTab === 'runs' &&
              runs.map((r) => (
                <div key={r.id} className="runrow">
                  <span className="mock-badge">MOCK_PROJECTION</span>
                  <b>{r.title}</b>
                  <small>{r.detail}</small>
                  <div style={{ marginTop: 6, display: 'flex', gap: 6 }}>
                    {r.status === 'approval' && (
                      <button
                        className="pillbtn on"
                        onClick={() => setApprovalModal({ runId: r.id, approve: true })}
                      >
                        内容を確認
                      </button>
                    )}
                    {(r.status === 'running' || r.status === 'watch') && (
                      <button
                        className="pillbtn"
                        onClick={() => setApprovalModal({ runId: r.id, approve: false })}
                      >
                        停止
                      </button>
                    )}
                  </div>
                </div>
              ))}
          </div>
        </aside>
      )}

      {flyOpen && (
        <nav
          className="homefly"
          onMouseEnter={() => {
            flyHoverRef.current = true;
            if (closeTimerRef.current) {
              window.clearTimeout(closeTimerRef.current);
              closeTimerRef.current = null;
            }
          }}
          onMouseLeave={() => {
            flyHoverRef.current = false;
            scheduleFlyClose();
          }}
        >
          <div className="chantop">
            <b>チャット</b>
            <button
              style={{ marginLeft: 'auto' }}
              onClick={() => {
                setFlyOpen(false);
                setFlyPinned(false);
              }}
            >
              ✕
            </button>
          </div>
          <div className="chanbody">
            <input
              className="homeSearch"
              value={flySearch}
              onChange={(e) => setFlySearch(e.target.value)}
              placeholder="チャットを検索"
            />
            {spaces[0].channels
              .filter((c) => c.name.toLowerCase().includes(flySearch.trim().toLowerCase()))
              .map((c) => (
                <button
                  key={c.id}
                  className={`chanrow ${
                    activeSpaceId === 'home' && activeChannelId === c.id ? 'selected' : ''
                  }`}
                  onClick={() => {
                    setActiveSpaceId('home');
                    setActiveChannelId(c.id);
                    setFlyOpen(false);
                    setFlyPinned(false);
                  }}
                >
                  💬 {c.name}
                </button>
              ))}
          </div>
        </nav>
      )}

      {activityOpen && (
        <div className="activityview">
          <div className="header">
            <div className="headtitle">
              <b>アクティビティ</b>
              <small>MOCK_PROJECTION · 実際の外部操作は動きません</small>
            </div>
            <button className="pillbtn" onClick={() => setActivityOpen(false)}>
              ✕ 閉じる
            </button>
          </div>
          <div className="activitybody">
            <div style={{ display: 'flex', gap: 6, marginBottom: 12 }}>
              {(
                [
                  ['all', 'すべて'],
                  ['running', '実行中'],
                  ['watch', '定期監視'],
                  ['approval', '承認待ち'],
                  ['done', '完了'],
                ] as [ActivityFilter, string][]
              ).map(([id, lbl]) => (
                <button
                  key={id}
                  className={`pillbtn ${activityFilter === id ? 'on' : ''}`}
                  onClick={() => setActivityFilter(id)}
                >
                  {lbl}
                </button>
              ))}
            </div>
            {runs
              .filter((r) => activityFilter === 'all' || r.status === activityFilter)
              .map((r) => (
                <div key={r.id} className="runrow">
                  <span className="mock-badge">MOCK_PROJECTION</span>
                  <b> {r.title}</b>
                  <div>{r.detail}</div>
                  <div style={{ marginTop: 8, display: 'flex', gap: 6 }}>
                    {r.status === 'approval' && (
                      <button
                        className="pillbtn on"
                        onClick={() => setApprovalModal({ runId: r.id, approve: true })}
                      >
                        内容を確認
                      </button>
                    )}
                    {(r.status === 'running' || r.status === 'watch') && (
                      <button
                        className="pillbtn"
                        onClick={() => setApprovalModal({ runId: r.id, approve: false })}
                      >
                        停止
                      </button>
                    )}
                  </div>
                </div>
              ))}
          </div>
        </div>
      )}

      {approvalModal && (
        <div className="modal-backdrop">
          <div className="modal">
            <span className="mock-badge">MOCK_PROJECTION</span>
            <h3 style={{ marginTop: 8 }}>
              {approvalModal.approve ? '操作内容を確認' : '作業を停止'}
            </h3>
            <p style={{ color: 'var(--muted)', fontSize: 12 }}>
              これはモックの操作確認です。実際の外部操作は発生しません。
            </p>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button className="pillbtn" onClick={() => setApprovalModal(null)}>
                キャンセル
              </button>
              <button
                className="pillbtn on"
                onClick={() => {
                  const targetStatus = approvalModal.approve ? 'approved' : 'stopped';
                  setRuns((prev) =>
                    prev.map((r) =>
                      r.id === approvalModal.runId ? { ...r, status: targetStatus } : r,
                    ),
                  );
                  setApprovalModal(null);
                }}
              >
                {approvalModal.approve ? '承認 (MOCK)' : '停止 (MOCK)'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
