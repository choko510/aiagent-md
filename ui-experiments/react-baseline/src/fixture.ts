export interface ChatMessage {
  id: string;
  who: 'you' | 'ai';
  text: string;
  time: string;
  revision: number;
}

export interface ChannelItem {
  id: string;
  name: string;
  desc: string;
  messages: ChatMessage[];
  pinned?: boolean;
  archived?: boolean;
}

export interface ThreadItem {
  id: string;
  name: string;
  origin: string;
  channelId: string;
  messages: ChatMessage[];
}

export interface NoteItem {
  title: string;
  text: string;
  source: string;
}

export interface SpaceItem {
  id: string;
  name: string;
  icon: 'home' | 'code' | 'plane' | 'chat';
  desc: string;
  messages: ChatMessage[];
  channels: ChannelItem[];
  threads: ThreadItem[];
  notes: NoteItem[];
}

export interface RunProjection {
  id: string;
  space: string;
  chat: string;
  title: string;
  status: 'running' | 'watch' | 'approval' | 'done' | 'stopped' | 'rejected' | 'approved';
  detail: string;
  progress: number;
  mockProjection: true;
}

export interface ArtifactItem {
  id: string;
  space: string;
  chat: string;
  name: string;
  kind: string;
  sizeLabel: string;
  text: string;
}

export function generateMessages(count: number): ChatMessage[] {
  const out: ChatMessage[] = new Array(count);
  for (let i = 0; i < count; i++) {
    const hour = String(9 + (Math.floor(i / 60) % 14)).padStart(2, '0');
    const min = String(i % 60).padStart(2, '0');
    const time = `${hour}:${min}`;
    const who: 'you' | 'ai' = i % 2 === 0 ? 'you' : 'ai';
    const idxStr = String(i).padStart(5, '0');
    const kind = i % 7;
    let text: string;
    switch (kind) {
      case 0:
        text = `[${idxStr}] スクロールアンカーと日本語IME入力の挙動を確認したいです。Check CJK wrapping and selection copy.`;
        break;
      case 1:
        text = `## 応答 #${i}: 仮想スクロールと高さキャッシュ\n\n現在 ${count} 件の可変長メッセージを保持しています。\n- 表示範囲のみをレイアウトし、フレーム時間を 16.7ms 以内に抑えます。\n- Visible range virtualization keeps frame time bounded under 60Hz.`;
        break;
      case 2:
        text = `## Code Sample #${i}\n\`\`\`rust\npub fn visible_range(offsets: &[f32], y: f32, h: f32) -> std::ops::Range<usize> {\n    let start = offsets.partition_point(|&top| top < y).saturating_sub(1);\n    let end = offsets.partition_point(|&top| top < y + h);\n    start..end\n}\n\`\`\`\n上記のバイナリサーチで 10,000 件でも O(log N) で可視範囲を算出します。`;
        break;
      case 3:
        text = `## Wave 0 実測項目 #${i}\n| Metric | Target | Notes |\n|---|---|---|\n| Private WS | 50-100 MiB | GUI process tree |\n| Frame p95 | <= 16.7 ms | 10k variable messages |\n| Queue cap | <= 32 | Coalesced 50 updates/s |\n日本語と英語が混在するテーブルセルの折り返しと高さ計測を確認します。`;
        break;
      case 4:
        text = `[${idxStr}] OK、次のステップとして Activity オーバーレイと右 4 タブパネル（スレッド・メモ・成果物・実行）の切替を確認しよう。`;
        break;
      case 5:
        text = `## 長文レビュー #${i}: 信頼境界とローカル投影\nWave 0 の PoC では Backend 権限を変更せず、\`MOCK_PROJECTION\` として承認ダイアログと停止フローを表示します。\n\n1. AI 生成 UI は認証・承認・停止ボタンを上書きしない。\n2. ストリーミング更新は結合キュー（最大 32 件）を経由し、入力中の IME コンポジションを破壊しない。\n3. Idle 時はイベント駆動の更新のみを使用し、CPU 使用率 1% 未満を維持する。\n\nThis preserves strict isolation while benchmarking real rendering throughput.`;
        break;
      default:
        text = `[${idxStr}] メモ保存とチャンネル分岐のテストメッセージ #${i} — variable height line check (ショートメッセージ).`;
        break;
    }
    out[i] = { id: `fx-${i}`, who, text, time, revision: 0 };
  }
  return out;
}

export function createSeedState() {
  const spaces: SpaceItem[] = [
    {
      id: 'home',
      name: 'ホーム',
      icon: 'home',
      desc: 'いつでも、ここから会話を始められます。',
      messages: [],
      threads: [],
      notes: [],
      channels: [
        {
          id: 'chat-ui',
          name: 'UI開発について',
          desc: '個人チャット',
          messages: [
            { id: 'h-1', who: 'you', text: 'aiagent-mdのUIを開発したい。', time: '09:04', revision: 0 },
            { id: 'h-2', who: 'ai', text: '開発の話題は専用スペースでも整理できます。', time: '09:05', revision: 0 },
          ],
        },
        {
          id: 'chat-trip',
          name: '年末の旅行プラン',
          desc: '個人チャット',
          messages: [
            { id: 'h-3', who: 'you', text: '年末の旅行プランを考えたい。', time: '09:06', revision: 0 },
            { id: 'h-4', who: 'ai', text: '旅程や雪道の情報をまとめていきましょう。', time: '09:07', revision: 0 },
          ],
        },
        {
          id: 'chat-car',
          name: 'プリウスの乗り心地',
          desc: '個人チャット',
          messages: [
            { id: 'h-5', who: 'you', text: '車の乗り心地を改善したい。', time: '昨日', revision: 0 },
            { id: 'h-6', who: 'ai', text: 'まず症状と走行条件を整理しましょう。', time: '昨日', revision: 0 },
          ],
        },
      ],
    },
    {
      id: 'dev',
      name: 'aiagent-md 開発',
      icon: 'code',
      desc: '軽量クライアント・宣言型UI・AIによる拡張機能',
      messages: [
        { id: 'd-1', who: 'you', text: 'Wave 4をマージしたので、次はPR #149のUI開発を進めたい。', time: '14:20', revision: 0 },
        { id: 'd-2', who: 'ai', text: '次はUIを中心に開発しましょう。バックエンドはそのまま活用し、軽量クライアントを実測しながら作っていきます。', time: '14:21', revision: 0 },
      ],
      channels: [
        { id: 'ui', name: 'UI・デザイン', desc: 'プロジェクトごとに会話', messages: [] },
        { id: 'ir', name: '宣言型UI・拡張', desc: 'AIが生成するUI', messages: [] },
        { id: 'perf', name: '性能・ベンチマーク', desc: '軽量クライアントの実測', messages: [] },
      ],
      threads: [
        {
          id: 'perf',
          name: 'Wave 0 実測スレッド',
          origin: 'メインチャット',
          channelId: 'main',
          messages: [
            { id: 'th-1', who: 'ai', text: 'React 19 と egui を同一フィクスチャで実測比較します。', time: '14:31', revision: 0 },
          ],
        },
      ],
      notes: [
        { title: '採用方針', text: 'eguiは実測してから判断。Reactはフォールバックとして維持。', source: 'メインチャット' },
      ],
    },
    {
      id: 'trip',
      name: '年末の旅行',
      icon: 'plane',
      desc: '12月29日〜1月3日（仮）・東北ドライブ計画',
      messages: [
        { id: 't-1', who: 'you', text: '年末年始に東北を車で回りたい。', time: '10:10', revision: 0 },
      ],
      channels: [
        { id: 'route', name: 'ルート・旅程', desc: '年末年始ドライブ', messages: [] },
        { id: 'snow', name: '雪・道路状況', desc: '雪道への備え', messages: [] },
      ],
      threads: [],
      notes: [{ title: '日程', text: '12/29〜1/3（仮）', source: 'メインチャット' }],
    },
  ];

  const runs: RunProjection[] = [
    {
      id: 'review',
      space: 'dev',
      chat: 'chat-ui',
      title: 'aiagent-mdのコードレビュー',
      status: 'running',
      detail: 'テスト結果を分析しています · 3エージェント',
      progress: 64,
      mockProjection: true,
    },
    {
      id: 'snow-watch',
      space: 'trip',
      chat: 'chat-trip',
      title: '東北の積雪情報を監視',
      status: 'watch',
      detail: '毎朝7:00 · 定期監視のサンプル',
      progress: 0,
      mockProjection: true,
    },
    {
      id: 'pr-create',
      space: 'dev',
      chat: 'chat-ui',
      title: 'GitHubへのPR作成',
      status: 'approval',
      detail: '変更内容を確認してください',
      progress: 90,
      mockProjection: true,
    },
    {
      id: 'report',
      space: 'dev',
      chat: 'chat-ui',
      title: 'UI設計メモを作成',
      status: 'done',
      detail: '成果物を保存しました',
      progress: 100,
      mockProjection: true,
    },
  ];

  const artifacts: ArtifactItem[] = [
    {
      id: 'ui-spec',
      space: 'dev',
      chat: 'chat-ui',
      name: 'UI設計メモ.md',
      kind: 'Markdown',
      sizeLabel: 'サンプル文書',
      text: '# UI設計メモ\n\n・個人チャットは1話題1チャット\n・スペース内はチャンネルで整理',
    },
  ];

  return { spaces, runs, artifacts };
}
