# aiagent-md — Spaces V8 実装 Orchestrator 指示書

Status: UI owner approved V8 visual/interaction direction; research #149 remains provisional. This document authorizes an autonomous, sequential implementation campaign from UI Wave 0 through UI Wave 4 in development branches, not a production release or a framework/contract lock. Wave 5 is excluded.

## 0. 開始命令・固定入力

あなたは choko510/aiagent-md のUI開発Orchestratorである。承認済みSpaces V8の体験を、既存Agent Harnessに接続した実用クライアントとして実装する。単なるHTMLモックの移植や新しいAIチャットアプリの別立ては禁止。既存Backend・権限・Task/Run・Device Agentを利用する。

- Repository: https://github.com/choko510/aiagent-md
- 現時点のmain: `9665cdcc4337afbf6ab425970a7fbdc2769b0282`（#148 Wave4、#112 ntlintマージ済み、Migration 0052まで）。開始前にfetchし、最新mainを固定して差分・schema versionを記録する。以降、既存Migrationは不変。
- UI研究: [PR #149](https://github.com/choko510/aiagent-md/pull/149)、固定HEAD `a15492eeb071444b28be976ff65bf2360fa0c8ad` の [cross-platform-generative-ui-research.md](https://github.com/choko510/aiagent-md/blob/a15492eeb071444b28be976ff65bf2360fa0c8ad/docs/08-interfaces/cross-platform-generative-ui-research.md) 全章。特にIR・安全境界・IME・測定・6 Wave・CUI-T01–22。
- UX基準: [spaces-v8.html](./spaces-v8.html)、75,146 bytes、SHA-256 `5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`、Git blob `1477d026e6f3f2b70421cb970c5f6e785033d606`。参照用HTMLは改変しない。hashを確認しブラウザでPC/モバイルを操作し、基準画像・操作トレースを取得する。
- `AGENTS.md`、現行ADR・spec-index・REST/SSE・web-chat-interface・Task/Run/Approval・artifact・Watch/Automation・Marketplace・Device・Runtime Cell/Sentinelを読む。#112のntlint UI/契約も現行機能一覧に含める。
- #149は調査・設計資料として維持し、独立した実装Draft PRを作る。参照PRと既存PRを無断更新しない。実装は最新mainをbaseにし、参照HTMLと本書は固定refから参照可能。main直接push、force-push、勝手なマージ、既存branch削除、本番解禁は禁止。
- 同時最大3 Subagent（reviewer・孫agentを含む）。Orchestratorは統合、仕様境界、shared fixture、進捗・証拠管理を担当。Wave内で依存が解消した作業だけを進める。各担当独立worktree。UI Wave 0→1→2→3→4 を一つの自律実装キャンペーンとして実行する。各Waveの適用受入ゲートと独立レビューを通過したら、ownerへの中間報告や追加指示を待たず、次Waveを自動開始する。Wave 0のPoCだけで終了してはならない。Wave 5は着手禁止。未検証の採用・正式contract lock・本番許可は行わない。

## 0.1 Agent改善キャンペーンとの並行実行（追加・優先）

[PR #159 / Agent Improvement Campaign](https://github.com/choko510/aiagent-md/blob/d4e58308d52e282975e3eb59c053a654b2567a58/docs/02-runtime/agent-improvement-campaign.md) を参照し、§1の排他的な変更所有権とhandoffを遵守する。UI側はweb/device-client/新client/UI IR・presentation/Space関連を所有し、Agent側はRuntime、Context、Memory retrieval、Gateway内部、Development内部、ResourceGovernorを所有する。UIのためにAgent側所有パスを直接編集しない。既存共有契約の後方互換追加はUI側で管理し、Agent側は開始時の公開契約に依存する。Agent内部への変更が必要ならhandoffを記録し、独立UI作業を継続。共通箇所の競合は後日の専用統合PRで単一担当が扱う。相手の未受入branchを取り込まない。

並行期間の既定は合計最大3 Subagent（UI 2枠・Agent 1枠、孫Agent/Reviewer含む）。本書の最大3という制約はUI単独実行時の上限であり、同時実行時はこの固定枠を優先する。既に稼働中のタスクを強制停止せず、枠が空いてから調整する。別実行環境では各側に固定上限を設定する。ユーザーが明示的に増枠した場合のみ変更可能。UI Wave 0→4の自動進行・安全ゲート・V8 UXは変更しない。

## 1. 固定UX契約（勝手に再設計しない）

V8は外観・情報階層・操作の基準であり、mock JS/localStorageやダミー状態を本番設計としてコピーしてはならない。重要な外観変更・ナビ変更はowner判断。画素の完全一致より機能的・操作的同等性とアクセシビリティ。共通デザイントークンはV8から抽出し、両テーマを保持。

### UX-01 個人チャット
- 1話題=1チャット。ホームは永続の単一インボックスにしない。新規は中央にタイトルとcomposer、初回送信で独立チャット作成しcomposerを下へ移す。
- 既存チャットはPCのホームアイコンhover 200msで横からoverlay履歴を表示。開閉でmainの幅を変えない。hover離脱は約180ms grace、homeからpanelへ移動中・検索入力focus中は閉じない。クリック固定、Escape・外側clickで閉じる、keyboard focusを戻す。touchはtap、hover必須にしない。
- 履歴から1操作で任意チャットへ移動。新規、検索、ピン留め、rename、archive/unarchive、削除確認。削除は実データ削除の契約・権限に従い、Run/証拠を無断削除しない。IDはstable。
- 本文最大幅約800px、短文は適切な間隔、長文Markdown/code/table/選択コピー、再接続、scroll anchor。ユーザーの選択位置・入力中のIMEをstream更新で破壊しない。

### UX-02 スペース・チャンネル
- 左縦rail: Home、Activity、separator、スペースicon、作成、下部profile/theme/settings。通知badgeは実際の未読・承認数から表示。個人チャット中はチャンネル列なし。
- スペースiconを押すとそのスペースのメインチャットが即時開く。PCではその時だけDiscord風のチャンネル列を表示。追加選択は不要。チャンネルは同一テーマ内の個別会話・メモを整理する。
- メッセージからスレッド/チャンネルを分岐し、起点参照を保持。親・子のhistoryやTask/Runを無条件に複製しない。スレッドは右panelで閲覧・送信。メモへの保存・共有範囲を明示。
- 個人チャットからspace作成・移動/コピーを提案可能。V8の旅行例（メイン、ルート・旅程、雪・道路状況、宿泊先・予算）をfixtureにする。AI提案カードは明示accept/dismiss。確定前は永続spaceやchannelを作らない。承諾した同一proposalを再送しても重複作成しない。コピーは許可済み会話/参照だけ、外部effect・approval・secret・Runを再実行/複製しない。

### UX-03 スマホ
- Discord方式: 縦space rail＋channel listのnavigation drawerと全画面chatを切替。上部横並びserver bar禁止。ホーム履歴もtapでdrawer。左上戻る・左端swipe（scroll/OS gestureとの衝突を避け、button fallback必須）。右panelは全画面/slide-over。タブの横はみ出しなし。
- 390px/360px、tablet、1440pxをfixture。safe area、keyboard inset、rotation、resume、large text、CJK preedit/commit、voice input、hardware keyboard、選択・copy/paste。送信Enterは変換中に発火させない。

### UX-04 Agent Activity
- 全space/個人chat横断のActivity center。すべて/実行中/定期監視/承認待ち/完了のfilter、originへのdeep link、Task/Runの現在状態と時刻、観測できる進捗、Watch schedule。停止/一時停止は既存権限・API、監視とRunを混同しない。
- Task/Run/Watch/Approval/Effectの既存状態機械が唯一の正本。表示用statusへのmappingを作る。UNKNOWN/timeout/stale/reconciliation/接続切断を成功表示しない。agent数や進捗%は実証可能な値だけ。隠れた思考を表示しない。
- 承認待ちbadge、認可済み操作の対象/内容/影響/期限/費用（取得可能なら）をtrusted dialogで表示。承認/却下は既存approval API、revision/epoch/expiry/idempotencyを正本で再検証。確認UIを閉じても勝手に承認しない。承認応答不明なら再取得・reconcile。UI上の状態変更だけで効果を成功扱いしない。

### UX-05 Workspace panel
- 右panelは開閉可能、スレッド/メモ/成果物/実行の4tab。通常チャットの表示を圧迫しない。scopeを現在のchat/space/threadに合わせ、切替時に古いdataが混入しない。
- 成果物は実Artifact ID/metadata・認可済みプレビュー/ダウンロード。文書・スライド・コード・画像等の型、loading/empty/error/unsupportedを表現。raw HTMLのmain DOM挿入、任意URL自動fetch、生成JS実行は不可。Web preview/Browser Liveは既存Brokerと許可境界に接続可能なときのみ。ObserveとTakeoverを区別し、未対応はdisabledと理由。
- 実行tabはredacted event/step/evidence、Run state、停止、承認、再接続を表示。独立Device Stopを壊さない。
- 将来のGenerative UIのmount先はchat response/右panelのbounded surface。trusted shell（auth/approval/stop/recovery）と分離。

### UX-06 Composer / settings
- chat/channel/thread単位の下書き、モデル選択、添付drag/drop・file picker、画像/ファイルのupload progress、失敗/再試行/cancel。V8の名前だけ保持・ダミー返答は製品では不可。既存Artifact/ingestion契約・サイズ/MIME/権限を使い、未接続時は明示的に無効。
- 選択modelはサーバーが許すmodel/routesだけ。秘密・API keysをtheme/extensionへ渡さない。設定はprofile入口から。既存Consoleの開発・ntlint・Browser・Device・Memory・Marketplace・モデル/予算設定へのアクセスを残す。

## 2. データ所有権と安全境界

- Personal Chat、Space、Channel、Thread、Message、Note、Artifact、Task/Runの関係を現行正本と照合する。SpaceはUX上の整理単位であり既存security Workspaceと無条件に同一視しない。reuse/mapping/new contractの比較表を先に作る。新規backend domainが必要なら既存owner契約との整合を独立レビューし、canonical JSON Schema→生成Rust/TS/Pydantic、scope・RLS・CAS・idempotency・削除/retain・migration expand/rollback testを設計。開始時点までの全既存Migration（少なくとも0001–0052）を変更しない。Wave0/1では新DB migration禁止。Wave2以降は必要最小限の後方互換な追加MigrationをDraft PR上で実装し、ローカル・CIの使い捨てDBで検証してよい（番号衝突・適用順・down/restore・旧client互換を確認）。これは共有契約の正式LOCK、本番DBへの適用、破壊的変更、権限拡大を承認するものではない。これらが不可避なら該当経路をBLOCKED_OWNERとし、独立部分を継続する。
- API/Backendを正本、clientはview projectionとローカル表示state。履歴/SSE cursorのdurabilityとreconnect/duplicate/out-of-order/410/snapshotを既存契約で処理。account switch/logoutでcache・draft・subscriptionを分離/消去。secret/raw sensitive payloadをlocalStorageへ保存しない。mock persistenceは本番データ層に持ち込まない。
- Python-firstを維持。Rust UIは候補。既存React/Tauri/Device Agentを撤去しない。Device Agentは独立の鍵・IPC・Stop・認可。UIクラッシュをRun停止とみなさない。現行React fallbackは独立起動可能。
- 生成UIはdata-only有限IR。任意JS/Rust/HTML/CSS/shader/remote component import禁止。schema+semantic validation（duplicate keys/IDs、unknown kinds、cycle、depth、node/byte、aggregate update caps、NaN/Inf、overflow、path/ref）とimmutable validated surface。projection allowlist、typed action intent、host scope/revision/epoch、server認可。外部effectは既存Gateway/Sentinel/approval/ledger経由。
- ephemeral返信UI（表示のみ）、永続theme/widget（明示save/enable・digest/CAS/revoke）、実行extension（隔離build/preview・grant・enable）は別lifecycle。themeは権限なし。previewは外部effect/secret/network不可。AIは自分自身の権限を承認しない。LKG・built-in safe-startは拡張より先に起動、独立復旧経路。WASMは後続optional Waveのみ、iOS/Android/Web初期無効。
- 実行Cell未配線（Wave4 AI-10）は別トラック。UIで未対応を隠したり危険なローカル実行にfallbackしたりしない。本番hard-off、two-VM、Sentinel、Credential Brokerを変更しない。

## 3. 実装Waveと担当

各Waveは最大3並列、共通契約は1人が所有。担当branchから統合branchへのDraft PR。同名があれば履歴・base・ownerを確認し安全に再利用/新規を判断。実行済み旧PoCがあれば再利用し、重複実装を避ける。最初から全Waveを同時に起動しない。

### 3.1 自律キャンペーン制御（必須・全Wave共通）

**開始から終了まで1回の指示で進める。** 以下を実行ループとし、計画や報告を書いただけで終了しない。実行環境が停止した場合は保存済み状態から再開可能にする（実行基盤にないバックグラウンド能力を仮定しない）。

1. 最新mainを取得し基準SHA、既存migration一覧、参照HTML hash、各PRの現況を固定。キャンペーン状態台帳を作成する。
2. Wave Nの担当・依存・変更パス所有者・受入試験を確定し、最大3並列で実装する。共通契約・fixtureを先に公開し、依存タスクを順に起動する。孫Agentとreviewerも上限に含め、レビュー枠が空くまで待機する。
3. ローカルで変更に対応した試験、既存回帰、build、lint、typecheckを実行し、成功した修正をまとめてpush。担当PRを独立レビューし、適用ゲートを満たす同一SHAだけを統合branchへ通常mergeする。
4. 統合HEADでCIと独立レビューを実施し、各ゲートの証拠・外部制約・未検証範囲を記録する。担当の自己申告だけでPASSにしない。P0/P1を解消してから当該経路を受入れる。
5. PASSまたは下記の部分受入規則を満たしたら、次Waveを自動開始する。中間報告は停止条件ではない。承認待ちを繰り返して全開発を停止させない。
6. Wave4終了時に最終統合Draft PRと全Wave報告を提出し停止。Wave5、main merge、production activation、実課金、実外部作用は実行しない。

**ブランチ累積規則**

| Wave | 統合branch | 開始点 |
|---|---|---|
| 0 | integration/ui-wave0-feasibility | 固定main |
| 1 | integration/ui-wave1-ui-engine | Wave0受入済み統合HEAD |
| 2 | integration/ui-wave2-product-client | Wave1受入済み統合HEAD |
| 3 | integration/ui-wave3-customization | Wave2受入済み統合HEAD |
| 4 | integration/ui-wave4-cross-platform | Wave3受入済み統合HEAD |

各Waveの統合Draft PRは原則直前Waveの統合branchをbaseとし、Wave0はmainをbaseとする。最終Wave4では固定mainを基準とする全Wave累積差分のDraft PRを別途作成（同一head/baseのPR重複は避け、必要なら最終PRをmainへretargetし旧baseとレビューSHAを記録）。子branchの統合はこのキャンペーン内の受入済み変更に限り許可する。mainへのmerge禁止。過去Waveの未受入変更を次Waveに混入させない。外部main更新が必要な場合は通常mergeし、差分・CI・受入SHAを再確認する。force-push禁止。

**自動判定・外部ゲート・停止条件**

- Wave0 renderer判断: eguiが必須の操作、CJK入力、選択・copy、a11y、同条件測定の適用基準を満たしたplatformは暫定native候補として進める。未達・未測定ならReact DOMを共通機能実装の既定にし、nativeをexperimental/disabledのままにする。nativeの実機不足でWave1–3の共有IR・React実装を止めない。Wave4で必要なtargetを再検証する。性能目標や安全条件を勝手に緩めず、採用根拠と反証をADR候補に残す。
- 契約判断: 現行仕様と矛盾しない後方互換の実装・暫定ADR・新規schemaの提案/試験は独立レビューを通して自動進行可能。PRODUCT_FIXED/LOCKED契約変更、信頼境界変更、権限拡大、破壊的migration、実課金/署名鍵利用・ストア提出等は別途明示承認が必要。承認を擬造しない。
- 状態区分: PASS（適用試験成功）、PARKED_EXTERNAL（SDK/実機/署名/外部環境などが不足）、BLOCKED_OWNER（上記明示承認が必要）、BLOCKED_DEPENDENCY（前提未受入）、FAIL（試験失敗）、NOT_RUN、NOT_APPLICABLE（理由必須）。未実施をPASSに変換しない。
- 部分受入: 未検証機能・platformをfeature flag等で無効化し、未検証部分に依存しない縦切り機能が実際に動作し、回帰・安全・共有契約ゲートが全てPASSなら、その独立経路を受入れて次Waveの独立作業へ進む。PARKED_EXTERNAL/BLOCKED_OWNERの依存閉包を台帳に記録する。共通基盤のP0/P1、認証/承認/Stop/データ分離破損、既存CI失敗を残したまま当該経路を統合しない。全経路がブロックされた場合のみキャンペーン停止。
- 再修正の上限: 1つのブロッカーにつき最大3修正・独立レビューラウンド（初回実装後）。同一原因のCI再実行は最大1回、環境障害の場合のみ。ローカル再現→根本原因修正→対象+関連試験→まとめてpush。上限超過はFAIL/BLOCKEDとして依存経路を隔離、独立経路は継続。無限ループ、gate削除、架空の検証は禁止。
- Wave4の署名/配布は開発用のビルド・パッケージング・検証まで。利用可能なローカル/CI SDKでbuild/testを実施し、実機や正規署名鍵がない場合はPARKED_EXTERNAL。鍵取得やストア提出を自動で行わない。

**永続台帳・再開**

統合branchの `docs/08-interfaces/ui-implementation-progress/` に campaign.md と wave-0.md〜wave-4.md（必要に応じて機械可読JSONも）を残す。状態・依存・担当・base/HEAD・PR/CI・試験結果・raw evidence path・残件・修正回数・次の操作をWave終了時および中断時に記録する。再開時はGitHub/ローカルの実態と照合し、完了済みタスクを重複実行しない。台帳更新後の最終HEADでも変更スコープに応じたCIを確認する。秘密や個人データを記録しない。時間/利用枠/実行環境の制約で中断する場合は再開コマンド・次タスクを記録して正確に報告する。

最終判定は `UI_WAVE4_CODE_ACCEPTED`（Wave0–4の適用開発ゲート全通過）、`UI_WAVE4_WITH_EXTERNAL_GATES`（Wave4まで独立経路を受入、外部制約等で無効化中の機能を明示）、`CAMPAIGN_BLOCKED`（共有前提または全実行可能経路が失敗）のいずれか。後二者を全機能完成と呼ばない。release/production-readyとは別判定。

### Wave 0 — V8を使った実用PoC・採用判断

**A / UI0-A / feat/ui0-a-chat-poc**: egui/eframe native Windows + WASMの第一候補PoC。V8のrail、hover履歴、個人チャット、スペース/チャンネル、右panel、activityを代表fixtureで描画。新規chat→初回送信、履歴選択、space直接main、thread、fake run/approval read projectionを一通り操作できる。100/10k可変長履歴、Markdown/code/table、text selection/copy、50 updates/s、CJK、scroll anchor、repaint抑制、bounded caches。既存Reactの同等fixture baselineを計測。TauriがDevice simulatorなら無関係なバイナリのRAM比を出さず、同等WebView2 harnessまたは比較不能を報告。独立experiments workspaceを優先、既存device-clientにPoC依存を追加しない。

**B / UI0-B / feat/ui0-b-mobile-feasibility**: iOS/Android・Windows/Web IMEとa11y。公式SDK/target、winit/wgpu/eframe、native input bridge、React DOM fallbackを比較。共通V8 fixtureでdrawer/back/swipe、IME、keyboard inset、safe area、touch、selection、screen reader。ビルド/エミュレータ/実機を区別。Xcode/署名/実機がないときPARKED_EXTERNAL。未検証targetの採用確定なし。

**C / UI0-C / feat/ui0-c-contract-mapping**: 最新mainのWeb API/client/components、Task/Run、auth/CSRF、SSE、artifact、Watch、Marketplace、ntlint、Deviceを実コード棚卸し。UX-01–06ごとに既存endpoint/event/type/owner/不足/gateの表を作る。Spaceとsecurity Workspaceの対応、共有fixture（stable ID, revision, mock data、render/intent expected、悪性cases）を早期公開。A2UI公式version/catalog/surface/data/action mapping、AG-UI/MCP Appsの別軸、canonical IR案、protected shell、feature flags、ADR候補。#149の旧main記述の差分を記録。正式schemaや本番backend変更は行わない。

Wave0 gate: V8代表操作の実行可能PoC、比較fixture、実測raw evidence、IME/a11y結果、API mapping、次Wave ADR候補。eguiは採用候補であって確定ではない。実機/性能欠落があれば該当targetの採用保留。既存Reactはfallbackとして維持。判定は POC_READY_FOR_DECISION / POC_READY_WITH_EXTERNAL_GATES / RENDERER_NOT_ACCEPTED。§3.1の自動判定に従い、実証済み範囲の暫定実装ADRを記録してWave1へ進む。eguiの不採用や実機不足だけを理由に全キャンペーンを停止しない。

### Wave 1 — 共通UI基盤（採用判断後）
A canonical IR/schema/semantic validator + typed intents + parity fixture、B React renderer/fallbackおよびV8 shell、C 選択済みnative renderer/catalog。A2UI subsetを早期固定、生成型、malformed/aggregate cap、fallback、safe-start。初版はchat surface/基本catalogとread/local interactions。実effectはまだ無効。既存owner境界と整合する後方互換な暫定契約（PROVISIONAL）として実装・試験を進める。正式ADR/contractのLOCKは別途owner承認後。egui不適合ならReact DOMを先行しnativeはoptional。

### Wave 2 — 実用V8クライアント
A chat/space/channel/thread/note persistenceとAPI/SSE adapter（不足契約は§2・§3.1に従い、後方互換なDraft実装を独立レビュー）、B V8 shell/composer/history/model/attachments/テーマと復旧、C Activity/approval/artifact/Run/Watch/既存Console機能統合。既存認証、承認、停止、ntlint、Device、Marketplaceを保持。feature flagで新旧切替、実Backend dev E2E。製品機能はmockで合格扱いしない。必要な機能が実装不能なら理由とdisabled状態を表示。初回利用可能版は適用gateを満たしたplatformのみ。

### Wave 3 — AI Customization Studio
A space/channel提案・AI IR生成とbounded repair、B preview/editor・theme/design tokens・LKG/safe-start、C persistent widget/Marketplace lifecycle・revoke/rollback。AI生成物自動有効化禁止。既存Skill/MCP能力とclient表示能力を区別。T07–10/T14/T19/T22と適用T01–06/T11を実施。

### Wave 4 — クロスプラットフォーム配布・最適化
A Windows packaging/native UX、B iOS/Android native/署名/実機、C Web/React fallback/性能。各platformのbuild, real device, releaseを区別。P01–P12適用分、24h soakは広範公開前。mobile store policyは実配布時に確認。検証済みplatformだけ有効にする。

### Wave 5 — optional高度拡張
A isolated WASM worker/ABIとhost/guest両予算、B A2UI/AG-UI/MCP Apps adapters、C catalog sharing/signing/update。安全性/ストアゲートが揃うまでdisabled。raw MCP HTML viewerは別ADR/隔離が必須。既存Agent権限の拡張なし。

## 4. 性能・測定契約

#149のP01–P12とCUI-T01–22を採用候補として参照。初期段階に全リリースゲートを強制しない。条件を揃えたrelease build、同一fixture/hardware/OS/DPI/font、5試行以上median/min/max/raw。launch p95は十分な独立試行（例100回以上）で算出。frame p95は十分なframeと試行別集計。GUI process tree（専用renderer/worker/WebView含む）のprivate working set、GPU/Device Agent/Backendは別列。Webは共有ブラウザとの差分。mobile footprintとWindows値は直接比較しない。
- 暫定目標: Windows GUI 50–100 MiB、同等baseline比30%以上削減、idle CPU 1%以下、cold first interactive p95 2秒以内、10k可変長履歴60Hzでframe p95 16.7ms以内、50 updates/sのbounded/coalesced queue。実測なしの保証禁止。
- P09転送量はWASM/JS/CSS/fonts/assets別、P10/P12はIME・a11y・lifecycle。未測定はNOT_RUN、実機なしはPARKED_EXTERNAL。UI threadでnetwork/重いdecode/parse/WASMを同期実行しない。
- V8のモックHTMLの容量・localStorage・ダミー処理を製品性能の証拠に使わない。

## 5. V8固有受入試験（UX-Tを既存CUI-Tと別管理）

以下は今後の製品受入目標。Wave0ではfixture操作とmappingまで、Wave1–2で有効な機能を実E2E、Wave3–4では追加機能と実機。適用外を理由付きで区別する。
| ID | 検証内容 |
|---|---|
| V8-T01 | Homeの新規→初回送信で独立chat、別chatに内容が混入しない |
| V8-T02 | hover 200ms・grace・overlayでmain幅不変、pointer/focus/escape/click/touch |
| V8-T03 | history検索、pin/rename/archive/delete確認、再起動/refresh後の状態 |
| V8-T04 | spaceを1clickでmain、channel切替、個人chatへ直接移動 |
| V8-T05 | thread/channel分岐起点、note scope、戻る/再読込 |
| V8-T06 | space提案accept/dismiss/replay、許可済みコピーのみ、Run再実行なし |
| V8-T07 | mobile drawer・戻る・swipe・横overflowなし、IME/keyboard/safe area |
| V8-T08 | chat/channel/threadごとのdraft、model許可list、添付upload failure/cancel |
| V8-T09 | Activityの実状態/filters/deep links、Watch/Run区別、通知badge |
| V8-T10 | Approvalの期限/二重click/失効/UNKNOWN/reconciliation、server拒否時UI偽成功なし |
| V8-T11 | panel 4tabs、scope切替、artifact preview/download、認可拒否、unsupported |
| V8-T12 | REST/SSE再接続/410/duplicate/out-of-order、refresh、logout/account切替cache purge |
| V8-T13 | theme切替・壊れたtheme/IRからbuilt-in復旧、trusted Stop/approvalを保護 |
| V8-T14 | 100/10k履歴、streaming 50/s、scroll anchor、選択/IME、実測 |
| V8-T15 | 既存Console/Device/ntlint/Marketplace等の機能入口と独立fallback維持 |

テストfixtureはサンプルのみ。Playwright/ChromiumでPC 1440px/mobile 390px/360px、必要ならFirefox/Edge/Safari/native。各screenのbaselineと実装画像、操作assertion、差異と理由。画素差だけの合格禁止。実際のiOS/Android/Windowsでの入力・swipe・GPU・a11yはブラウザサイズ模擬と区別する。ログに秘密/生chatを含めない。

## 6. CI・統合・最終報告（Wave4終了時）

- 既存CIを弱めず、ui path-specific build/testを用意。Web build必須試験はE2E shard、Core/E2Eのcoverage重複/欠落を確認。skip/continue-on-errorでgreenにしない。依存pin/lock・license/SBOM、他OSSコードは権利確認前にコピーしない。
- ローカルでformat/lint/typecheck/unit/build/対象E2Eをまとめて検証してからpush。CIを1エラーずつのデバッガーにしない。既存React `npm --prefix web ci && npm --prefix web run build` と変更に応じた既存CI。CI job成功と実機/本番安全を分ける。
- 最終報告: base/HEAD/個別PR/祖先包含、git diffと不変条件、全適用CI run/job links、V8-T01–15/CUI-T/P01–12のstatus、各platform SOURCE_READ/BUILD/EMULATOR/REAL_DEVICE/NOT_RUN、raw performance evidence、screenshots、P0/P1/P2、API gap/外部ゲート、採用ADR候補・次Wave依存。Wave0〜4の累積差分・受入HEAD・残存ゲート一覧、最終キャンペーン判定、platform別の利用可能機能と未検証/disabled機能を併記。P0/P1未解決でproduct-ready宣言禁止。CODE_ACCEPTED / ACTIVATION_READY / VERIFIED_LIVEを区別。
- main merge、本番解禁、実課金、live external actions、force-push、既存branch削除を行わない。backend AI-10残存実行境界は別issueとして記録し、UIから迂回しない。

最終目的は、個人チャットの手軽さ、Discord風Spaceの整理力、自律Agentの実行・承認・成果物を統合すること。V8はUXの基準、既存Agent Harnessは権限と実行の正本。両者を安全に結ぶ。
