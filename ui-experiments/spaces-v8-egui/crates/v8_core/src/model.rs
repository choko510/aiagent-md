use serde::{Deserialize, Serialize};
use std::collections::HashMap;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AuthorRole {
    You,
    Ai,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AttachmentChip {
    pub name: String,
    pub size_bytes: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatMessage {
    pub id: String,
    pub who: AuthorRole,
    pub text: String,
    pub time: String,
    #[serde(default)]
    pub revision: u64,
    #[serde(default)]
    pub files: Vec<AttachmentChip>,
    #[serde(default)]
    pub branches: Vec<String>,
    #[serde(default)]
    pub channel_links: Vec<String>,
    #[serde(default)]
    pub space_link: Option<String>,
    #[serde(default)]
    pub suggestion: Option<String>,
    #[serde(default)]
    pub dismissed: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NoteItem {
    pub title: String,
    pub text: String,
    pub source: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ThreadItem {
    pub id: String,
    pub name: String,
    pub origin: String,
    pub channel_id: String,
    pub messages: Vec<ChatMessage>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChannelItem {
    pub id: String,
    pub name: String,
    pub desc: String,
    pub messages: Vec<ChatMessage>,
    #[serde(default)]
    pub notes: Vec<NoteItem>,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub archived: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SpaceIcon {
    Home,
    Code,
    Plane,
    Chat,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SpaceItem {
    pub id: String,
    pub name: String,
    pub icon: SpaceIcon,
    pub desc: String,
    pub messages: Vec<ChatMessage>,
    #[serde(default)]
    pub channels: Vec<ChannelItem>,
    #[serde(default)]
    pub threads: Vec<ThreadItem>,
    #[serde(default)]
    pub notes: Vec<NoteItem>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RunStatus {
    Running,
    Watch,
    Approval,
    Done,
    Stopped,
    Rejected,
    Approved,
}

impl RunStatus {
    pub fn label_ja(self) -> &'static str {
        match self {
            RunStatus::Running => "実行中",
            RunStatus::Watch => "定期監視中",
            RunStatus::Approval => "承認待ち",
            RunStatus::Done => "完了",
            RunStatus::Stopped => "停止済み",
            RunStatus::Rejected => "却下済み",
            RunStatus::Approved => "承認済み（MOCK）",
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunProjection {
    pub id: String,
    pub space: String,
    pub chat: String,
    pub title: String,
    pub status: RunStatus,
    pub detail: String,
    pub progress: u8,
    /// Explicit marker so mock projection is never confused with live execution authority.
    pub mock_projection: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ArtifactItem {
    pub id: String,
    pub space: String,
    pub chat: String,
    pub name: String,
    pub kind: String,
    pub size_label: String,
    pub text: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RightTab {
    Threads,
    Notes,
    Artifacts,
    Runs,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActivityFilter {
    All,
    Running,
    Watch,
    Approval,
    Done,
}

impl ActivityFilter {
    pub fn label_ja(self) -> &'static str {
        match self {
            ActivityFilter::All => "すべて",
            ActivityFilter::Running => "実行中",
            ActivityFilter::Watch => "定期監視",
            ActivityFilter::Approval => "承認待ち",
            ActivityFilter::Done => "完了",
        }
    }

    pub fn matches(self, status: RunStatus) -> bool {
        match self {
            ActivityFilter::All => true,
            ActivityFilter::Running => status == RunStatus::Running,
            ActivityFilter::Watch => status == RunStatus::Watch,
            ActivityFilter::Approval => status == RunStatus::Approval,
            ActivityFilter::Done => status == RunStatus::Done,
        }
    }
}

pub const MODELS: [&str; 4] = ["Auto", "Fast", "Reasoning", "Local model"];

#[derive(Debug, Clone)]
pub struct AppState {
    pub active_space: String,
    pub active_channel: String,
    pub home_chat: String,
    pub light: bool,
    pub panel_open: bool,
    pub active_tab: RightTab,
    pub active_thread: Option<String>,
    pub activity_open: bool,
    pub activity_filter: ActivityFilter,
    pub spaces: Vec<SpaceItem>,
    pub runs: Vec<RunProjection>,
    pub artifacts: Vec<ArtifactItem>,
    pub drafts: HashMap<String, String>,
    pub models: HashMap<String, usize>,
    pub next_seq: u64,
}

impl AppState {
    pub fn seed() -> Self {
        let home = SpaceItem {
            id: "home".into(),
            name: "ホーム".into(),
            icon: SpaceIcon::Home,
            desc: "いつでも、ここから会話を始められます。".into(),
            messages: vec![],
            channels: vec![
                ChannelItem {
                    id: "chat-ui".into(),
                    name: "UI開発について".into(),
                    desc: "個人チャット".into(),
                    messages: vec![
                        simple_msg("h-1", AuthorRole::You, "aiagent-mdのUIを開発したい。", "09:04", None),
                        simple_msg(
                            "h-2",
                            AuthorRole::Ai,
                            "開発の話題は専用スペースでも整理できます。",
                            "09:05",
                            Some("dev"),
                        ),
                    ],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
                ChannelItem {
                    id: "chat-trip".into(),
                    name: "年末の旅行プラン".into(),
                    desc: "個人チャット".into(),
                    messages: vec![
                        simple_msg("h-3", AuthorRole::You, "年末の旅行プランを考えたい。", "09:06", None),
                        simple_msg(
                            "h-4",
                            AuthorRole::Ai,
                            "旅程や雪道の情報をまとめていきましょう。",
                            "09:07",
                            Some("trip"),
                        ),
                    ],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
                ChannelItem {
                    id: "chat-car".into(),
                    name: "プリウスの乗り心地".into(),
                    desc: "個人チャット".into(),
                    messages: vec![
                        simple_msg("h-5", AuthorRole::You, "車の乗り心地を改善したい。", "昨日", None),
                        simple_msg(
                            "h-6",
                            AuthorRole::Ai,
                            "まず症状と走行条件を整理しましょう。",
                            "昨日",
                            None,
                        ),
                    ],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
            ],
            threads: vec![],
            notes: vec![],
        };

        let dev = SpaceItem {
            id: "dev".into(),
            name: "aiagent-md 開発".into(),
            icon: SpaceIcon::Code,
            desc: "軽量クライアント・宣言型UI・AIによる拡張機能".into(),
            messages: vec![
                simple_msg(
                    "d-1",
                    AuthorRole::You,
                    "Wave 4をマージしたので、次はPR #149のUI開発を進めたい。",
                    "14:20",
                    None,
                ),
                simple_msg(
                    "d-2",
                    AuthorRole::Ai,
                    "次はUIを中心に開発しましょう。バックエンドはそのまま活用し、軽量クライアントを実測しながら作っていきます。",
                    "14:21",
                    None,
                ),
                simple_msg(
                    "d-3",
                    AuthorRole::You,
                    "Discordみたいに、プロジェクトごとに会話やメモをまとめたい。",
                    "14:25",
                    None,
                ),
                ChatMessage {
                    id: "d-4".into(),
                    who: AuthorRole::Ai,
                    text: "スペースを選ぶだけで、そのプロジェクトの会話が開く構成にしましょう。細かい話題はチャンネルに整理したり、今の会話からスレッドに分岐させたりできます。".into(),
                    time: "14:26".into(),
                    revision: 0,
                    files: vec![],
                    branches: vec!["perf".into()],
                    channel_links: vec!["ui".into(), "ir".into()],
                    space_link: None,
                    suggestion: None,
                    dismissed: false,
                },
                simple_msg(
                    "d-5",
                    AuthorRole::You,
                    "それなら普段の会話と開発の整理を両立できそう。",
                    "14:28",
                    None,
                ),
            ],
            channels: vec![
                ChannelItem {
                    id: "ui".into(),
                    name: "UI・デザイン".into(),
                    desc: "プロジェクトごとに会話やメモをまとめたい".into(),
                    messages: vec![
                        simple_msg("du-1", AuthorRole::You, "Discordらしさは残したいけど、階層は深くしたくない。", "14:27", None),
                        simple_msg("du-2", AuthorRole::Ai, "スペース内ではチャンネルを使い、細かい分岐はスレッドとして開きましょう。", "14:28", None),
                    ],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
                ChannelItem {
                    id: "ir".into(),
                    name: "宣言型UI・拡張".into(),
                    desc: "AIが生成するUIの仕組み".into(),
                    messages: vec![
                        simple_msg("di-1", AuthorRole::Ai, "共通IRとValidatorを用意し、生成UIから基幹機能を分離します。", "14:29", None),
                    ],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
                ChannelItem {
                    id: "perf".into(),
                    name: "性能・ベンチマーク".into(),
                    desc: "軽量クライアントの実測".into(),
                    messages: vec![
                        simple_msg("dp-1", AuthorRole::Ai, "同じチャット履歴を使用してReactとeguiを比較します。", "14:31", None),
                    ],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
            ],
            threads: vec![ThreadItem {
                id: "perf".into(),
                name: "Wave 0 実測スレッド".into(),
                origin: "スペースを選ぶだけで、そのプロジェクトの会話が開く構成にしましょう。".into(),
                channel_id: "main".into(),
                messages: vec![
                    simple_msg("th-1", AuthorRole::Ai, "100件と10,000件の可変高さ履歴で仮想スクロールと50 updates/sの結合キューを検証します。", "14:31", None),
                ],
            }],
            notes: vec![
                NoteItem {
                    title: "採用方針".into(),
                    text: "eguiは実測してから判断。Reactはフォールバックとして維持。".into(),
                    source: "メインチャット".into(),
                },
                NoteItem {
                    title: "安全境界".into(),
                    text: "AI生成UIが認証・承認・停止・復旧を変更できないようにする。".into(),
                    source: "宣言型UI・拡張".into(),
                },
            ],
        };

        let trip = SpaceItem {
            id: "trip".into(),
            name: "年末の旅行".into(),
            icon: SpaceIcon::Plane,
            desc: "12月29日〜1月3日（仮）・東北ドライブ計画".into(),
            messages: vec![
                simple_msg("t-1", AuthorRole::You, "年末年始に東北を車で回りたい。雪道も考慮して旅程を組もう。", "10:10", None),
                ChatMessage {
                    id: "t-2".into(),
                    who: AuthorRole::Ai,
                    text: "まず日程と移動ルートをここにまとめます。雪・道路状況、宿泊先は別の話題として検討できます。\n※このモックの内容は計画例で、実際の予報ではありません。".into(),
                    time: "10:11".into(),
                    revision: 0,
                    files: vec![],
                    branches: vec![],
                    channel_links: vec!["route".into(), "snow".into(), "stay".into()],
                    space_link: None,
                    suggestion: None,
                    dismissed: false,
                },
            ],
            channels: vec![
                ChannelItem {
                    id: "route".into(),
                    name: "ルート・旅程".into(),
                    desc: "年末年始のドライブ".into(),
                    messages: vec![simple_msg("tr-1", AuthorRole::Ai, "日ごとの移動ルートを考えるチャンネルです。", "10:12", None)],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
                ChannelItem {
                    id: "snow".into(),
                    name: "雪・道路状況".into(),
                    desc: "雪道への備え".into(),
                    messages: vec![simple_msg("ts-1", AuthorRole::Ai, "冬用タイヤ・道路規制・天候の確認事項をまとめます。", "10:13", None)],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
                ChannelItem {
                    id: "stay".into(),
                    name: "宿泊先・予算".into(),
                    desc: "旅行の予算".into(),
                    messages: vec![],
                    notes: vec![],
                    pinned: false,
                    archived: false,
                },
            ],
            threads: vec![],
            notes: vec![
                NoteItem {
                    title: "日程".into(),
                    text: "12/29〜1/3（仮）".into(),
                    source: "メインチャット".into(),
                },
                NoteItem {
                    title: "出発前の確認".into(),
                    text: "道路規制、タイヤ、天気、宿泊先を確認する。".into(),
                    source: "旅行計画".into(),
                },
            ],
        };

        Self {
            active_space: "home".into(),
            active_channel: "chat-ui".into(),
            home_chat: "chat-ui".into(),
            light: false,
            panel_open: false,
            active_tab: RightTab::Threads,
            active_thread: None,
            activity_open: false,
            activity_filter: ActivityFilter::All,
            spaces: vec![home, dev, trip],
            runs: vec![
                RunProjection {
                    id: "review".into(),
                    space: "dev".into(),
                    chat: "chat-ui".into(),
                    title: "aiagent-mdのコードレビュー".into(),
                    status: RunStatus::Running,
                    detail: "テスト結果を分析しています · 3エージェント".into(),
                    progress: 64,
                    mock_projection: true,
                },
                RunProjection {
                    id: "snow-watch".into(),
                    space: "trip".into(),
                    chat: "chat-trip".into(),
                    title: "東北の積雪情報を監視".into(),
                    status: RunStatus::Watch,
                    detail: "毎朝7:00 · 定期監視のサンプル".into(),
                    progress: 0,
                    mock_projection: true,
                },
                RunProjection {
                    id: "pr-create".into(),
                    space: "dev".into(),
                    chat: "chat-ui".into(),
                    title: "GitHubへのPR作成".into(),
                    status: RunStatus::Approval,
                    detail: "変更内容を確認してください".into(),
                    progress: 90,
                    mock_projection: true,
                },
                RunProjection {
                    id: "report".into(),
                    space: "dev".into(),
                    chat: "chat-ui".into(),
                    title: "UI設計メモを作成".into(),
                    status: RunStatus::Done,
                    detail: "成果物を保存しました".into(),
                    progress: 100,
                    mock_projection: true,
                },
            ],
            artifacts: vec![
                ArtifactItem {
                    id: "ui-spec".into(),
                    space: "dev".into(),
                    chat: "chat-ui".into(),
                    name: "UI設計メモ.md".into(),
                    kind: "Markdown".into(),
                    size_label: "サンプル文書".into(),
                    text: "# UI設計メモ\n\n・個人チャットは1話題1チャット\n・スペース内はチャンネルで整理\n・生成UIは保護された操作領域を変更しない".into(),
                },
                ArtifactItem {
                    id: "bench".into(),
                    space: "dev".into(),
                    chat: "chat-ui".into(),
                    name: "性能比較プラン.md".into(),
                    kind: "Markdown".into(),
                    size_label: "サンプル文書".into(),
                    text: "# 性能比較\n\nReact / egui を同一条件で比較。\nWave 0 ベンチマークハーネスで実測します。".into(),
                },
                ArtifactItem {
                    id: "trip-plan".into(),
                    space: "trip".into(),
                    chat: "chat-trip".into(),
                    name: "年末旅行メモ.md".into(),
                    kind: "Markdown".into(),
                    size_label: "サンプル文書".into(),
                    text: "# 年末旅行（仮）\n12/29〜1/3\n・移動ルート\n・道路規制と積雪\n・宿泊・予算\n※実際の予報・予約ではありません。".into(),
                },
            ],
            drafts: HashMap::new(),
            models: HashMap::new(),
            next_seq: 1,
        }
    }

    pub fn current_space(&self) -> &SpaceItem {
        self.spaces
            .iter()
            .find(|s| s.id == self.active_space)
            .unwrap_or(&self.spaces[0])
    }

    pub fn current_space_mut(&mut self) -> &mut SpaceItem {
        let id = self.active_space.clone();
        if let Some(idx) = self.spaces.iter().position(|s| s.id == id) {
            &mut self.spaces[idx]
        } else {
            &mut self.spaces[0]
        }
    }

    pub fn current_messages(&self) -> &[ChatMessage] {
        let sp = self.current_space();
        if self.active_channel != "main" {
            if let Some(ch) = sp.channels.iter().find(|c| c.id == self.active_channel) {
                return &ch.messages;
            }
        }
        &sp.messages
    }

    pub fn current_messages_mut(&mut self) -> &mut Vec<ChatMessage> {
        let ch_id = self.active_channel.clone();
        let sp = self.current_space_mut();
        if ch_id != "main" {
            if let Some(idx) = sp.channels.iter().position(|c| c.id == ch_id) {
                return &mut sp.channels[idx].messages;
            }
        }
        &mut sp.messages
    }

    pub fn current_channel_name(&self) -> &str {
        let sp = self.current_space();
        if self.active_channel != "main" {
            if let Some(ch) = sp.channels.iter().find(|c| c.id == self.active_channel) {
                return &ch.name;
            }
        }
        if sp.id == "home" {
            "新しいチャット"
        } else {
            "メインチャット"
        }
    }

    pub fn current_channel_desc(&self) -> &str {
        let sp = self.current_space();
        if self.active_channel != "main" {
            if let Some(ch) = sp.channels.iter().find(|c| c.id == self.active_channel) {
                return &ch.desc;
            }
        }
        &sp.desc
    }

    pub fn pending_count(&self, space_id: Option<&str>) -> usize {
        self.runs
            .iter()
            .filter(|r| {
                r.status == RunStatus::Approval
                    && space_id.map_or(true, |sid| r.space == sid)
            })
            .count()
    }

    pub fn draft_key(&self) -> String {
        format!("{}:{}", self.active_space, self.active_channel)
    }

    pub fn select_space(&mut self, space_id: &str) {
        if !self.spaces.iter().any(|s| s.id == space_id) {
            return;
        }
        self.activity_open = false;
        self.active_space = space_id.to_string();
        if space_id == "home" {
            let valid = self
                .current_space()
                .channels
                .iter()
                .any(|c| c.id == self.home_chat && !c.archived);
            self.active_channel = if valid {
                self.home_chat.clone()
            } else {
                "main".into()
            };
            self.panel_open = false;
        } else {
            // UX-02: clicking a Space opens its main channel immediately
            self.active_channel = "main".into();
        }
        self.active_thread = None;
        self.active_tab = RightTab::Threads;
    }

    pub fn select_channel(&mut self, channel_id: &str) {
        self.activity_open = false;
        if channel_id != "main"
            && !self
                .current_space()
                .channels
                .iter()
                .any(|c| c.id == channel_id)
        {
            return;
        }
        self.active_channel = channel_id.to_string();
        if self.active_space == "home" {
            self.home_chat = channel_id.to_string();
            self.panel_open = false;
        }
        self.active_thread = None;
        self.active_tab = RightTab::Threads;
    }

    pub fn next_uid(&mut self, prefix: &str) -> String {
        let id = format!("{prefix}-{}", self.next_seq);
        self.next_seq += 1;
        id
    }
}

pub fn simple_msg(
    id: &str,
    who: AuthorRole,
    text: &str,
    time: &str,
    space_link: Option<&str>,
) -> ChatMessage {
    ChatMessage {
        id: id.to_string(),
        who,
        text: text.to_string(),
        time: time.to_string(),
        revision: 0,
        files: vec![],
        branches: vec![],
        channel_links: vec![],
        space_link: space_link.map(|s| s.to_string()),
        suggestion: None,
        dismissed: false,
    }
}
