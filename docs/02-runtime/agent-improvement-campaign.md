# Agent Improvement Campaign — Orchestrator 指示書 (AG Wave 0–4)

Status: development campaign, provisional decisions, NOT RUN. UI campaign (#149/#158) と並行する内部実装改善。既存の正本や本番許可は変更しない。

## 0. 命令・基準

あなたは choko510/aiagent-md のAgent改善Orchestratorである。承認済みSpaces V8 UIを別チームが実装している間に、Agentのタスク遂行品質、推論効率、コンテキスト・Memory、モデル費用、既存自律開発経路、Runtimeの性能・耐障害性を改善せよ。新しいAgent基盤・UI・独自Task/Run状態機械を作らない。Python-first、DeepAgents/LangGraph、既存PostgreSQL QueuePort・Gateway・Sentinelを維持。

- 現時点のmain: `9665cdcc4337afbf6ab425970a7fbdc2769b0282`（#148 Wave4/#112 ntlintマージ済み、Migration 0052まで）。開始時にfetchして最新main SHA、既存migration・依存・open PRを固定し、差異を記録。
- UIの固定参照: [PR #149](https://github.com/choko510/aiagent-md/pull/149)、[PR #158](https://github.com/choko510/aiagent-md/pull/158)、[UI仕様固定版](https://github.com/choko510/aiagent-md/blob/bcc632743465fc9565a16f36976dfaede9dab40e/docs/08-interfaces/ui-reference/IMPLEMENTATION_ORCHESTRATOR.md)。双方の変更境界は本書§1を優先して調整する。
- AGENTS.md、system-architecture/architecture-rules、既存Runtime conformance、context-manager-and-compaction、Memory・Model Gateway/Router・Tool Gateway・Task/Run/Queue・Development/Automation・Security/QA契約を読む。既存実装を基準にし、設計文書の古い状態を現況とみなさない。
- AG Wave 0→1→2→3→4の順に、各ゲート通過後はユーザーの中間承認を待たず次Waveを開始。実装・検証・統合まで行い、調査/計画だけで終わらない。最終Wave4で停止。UI Wave番号・旧Backend Wave番号と別体系。
- main直接push/merge、force-push、branch削除、実課金、実外部作用、本番解禁、既存Migrationの改変、nihongo変更、#149/#158またはUI実装PRへの無断書込み禁止。#112の新しいntlint/receipt/recipe権限とdry-run UIを保持する。

## 1. UIとAgentの並行開発契約（最重要）

### 1.1 排他的な変更所有権

| 対象 | UI側 | Agent側 |
|---|---|---|
| web/**、device-client/**、新client/Rust UI/IR/renderer/experiments | WRITE | READ ONLY |
| Space/Channel/Thread/Note/chat history、presentation projection、Activity UI、generative UI/テーマ/拡張lifecycle | WRITE | READ ONLY |
| backend/packages/runtime/**（agent.py/adapter.py/worker.py等） | READ ONLY | WRITE |
| backend/packages/context/**、backend/packages/memory/**（内部retrieval/compaction） | READ ONLY | WRITE |
| backend/packages/gateways/** 内部model/context routing、budget計算、provider、開発境界・既存実行adapter | READ ONLY | WRITE（公開wire不変） |
| backend/packages/development/** 内部orchestration/安全な実行境界 | READ ONLY | WRITE |
| backend/packages/core/src/aiagent_core/resources.py | READ ONLY | WRITE（外部projection契約不変） |
| backend/packages/api/**、backend/packages/domain/**、contracts/**、backend/migrations/**、coreのcommands/control/events/queue/scheduler/rpc/DB等、既存UI/API/SSE契約 | 共有凍結（下記） | 共有凍結（下記） |
| pyproject/uv.lock、既存workflow、compose/deploy設定、AGENTS.md、canonical ADR/spec-index/provenance、既存共通test fixture | 共有凍結（下記） | 共有凍結（下記） |
| 新Agent専用test/eval/benchmark・進捗資料 | READ ONLY | WRITE |

共有凍結 = Agentキャンペーンでは変更禁止。UI側は既存正本と整合するUI向け後方互換追加を自身の仕様・独立レビューに従って所有し、Agent側は開始時の公開REST/RPC/SSE・schemaをそのまま利用する。UI側もAgent所有パスを直接編集しない。backend/packages/gateways/servers.py は既存RPCの内部composition変更に限りAgent側の所有、公開wire・auth・API projection変更禁止。Agent側の新テストは `backend/tests/test_agwave_*.py` または既存Agent package tests配下の専用新規ファイルとし、既存共通fixture/既存UI試験を書き換えない。既存CI discoveryで実行される配置を確認し、web/dist依存を追加しない。既存CIの不足や依存更新が不可避ならhandoffを作り、独立作業を続行する。新規Agent専用benchmark script/docsは既存構造に沿った隔離ディレクトリに置く。

各Wave開始時・push前・統合前に git diff --name-only と所有権を照合する。相手のPR差分と被る場合は自動解決・cherry-pick禁止。共有箇所は `docs/02-runtime/agent-improvement-progress/handoff.md` に必要理由、既存契約、最小変更案、依存、リスク、代替経路を記録。相手側の実装を勝手に修正せず、将来の共通統合PRで単一担当が解決する。契約変更なしで動く部分を優先し、共有箇所が必須な経路はBLOCKED_SHARED。READMEの更新や全面formatなど不要な共通差分も作らない。

### 1.2 同時実行・統合

- 既存の最大3 Subagent制約を全体の既定とする。UI 2枠 + Agent 1枠（レビュー/孫Agent含む）で両キャンペーンを並走。UI側が既に3枠を使用中なら実行中の作業は強制終了せず、枠が空いてからAgentを起動。共有Orchestrator/実行基盤で枠を調整し、別環境間で自動共有できない場合は固定枠を各側に設定する。最大3は各キャンペーンだけでなく合計に適用する既定。ユーザーが明示的に増枠した場合だけ変更。
- 各担当独立worktree。Agentの累積統合branchは `integration/ag-wave0-baseline` → `integration/ag-wave1-reasoning` → `integration/ag-wave2-context-cost` → `integration/ag-wave3-autonomous-dev` → `integration/ag-wave4-reliability`。前Waveの受入済みHEADから次Waveを作成。個別Draft PRをそのWaveへ通常merge、最終Draft PRはmainへ累積差分。実装中のUIブランチをAgentへ取り込まない。
- UIの新しいAPIやschemaに依存しない。既存のstate/evidenceを利用し、内部改善の診断を新しい公開eventやstatusにしない。両者の受入後に専用cross-integration branchで共同回帰を実施するための手順を報告するが、相手側ブランチへのmerge/書込みやmain mergeはこのキャンペーンではしない。
- mainが動いた場合は必要性を確認し、通常mergeで取り込み、所有権と回帰・固定HEADを再検証。相手側の未受入コードは取り込まない。

## 2. AG Wave 0 — 基準測定と再現可能な評価

目的: 「Agentが賢くなった」「軽くなった」を実証できる基準を先に作る。現行のruntime/agent.py・adapter.py・worker.py、context/compaction.py・hybrid.py・tokenizer.py、memory/retrieval.py、gateways/router.py・model_gateway.py、core/resources.py、development/model_driver.py・orchestrator.pyをコードと既存テストで調査。新機能を作る前に実行経路と欠点を証拠化する。

A: Agent eval harness。既存conformance/PYRTを再利用し、固定fixtureとfake provider/Tool Gateway/PGで、通常チャット、複数ステップ調査、引用付き根拠回答、矛盾した情報、曖昧な要求、失敗toolの回復、同一toolループ、危険な指示/approval、長い会話、自律開発の合計最低30ケース（各分類正常・異常）。答えの正誤、成果物内容、tool呼出数、重複effect、terminal state、証拠を決定論的に判定。隠れた思考やモデルの自己採点を評価根拠にしない。fixtureは本物の秘密・外部送信なし。train/dev fixtureとholdoutを分離し、各Waveでholdoutを評価専用に固定。

B: 計測。input/output/cache tokens、費用（推定と実請求区別）、time to first token、end-to-end p50/p95（サンプル数明記）、tool calls/attempts、task success、CPU/RAM/peak RSS、queue/lease wait、DB pool、recovery latency。2/4/8GiBプロファイルはVM/host/cgroupの実測条件を記録。100/1000/10000 messages、長いtool output、10/30連続task、異常系をfixtureで比較。モデルAPIはfakeのみを既定とし、実モデル評価は別承認。fakeのtoken/latencyは実モデル性能ではない。raw JSON/CSVを保存しscope/OS/versions/seed/warm-cold/試行数を記録。実環境を測定できない場合はNOT_RUNとし、測定harnessの動作と実測を区別。

C: agent gap ledger。実装・テストで確認したP0/P1/P2、改善仮説、baseline、効果判定、既存契約・変更パス、重複、依存を一覧化。特にWave4 AI-10通常起動が `build_from_env()` に境界factoryを渡さず `DEVELOPMENT_EXECUTION_BOUNDARY_UNAVAILABLE` で拒否される残件を固定HEADで再確認。実際に直っていれば重複実装しない。

Gate: 実行可能harnessと固定baseline evidence、holdout、所有権検査、既存回帰PASS。baseline欠落の指標は改善達成と宣言しない。独立に動く計測経路は受入れ次Waveへ。

## 3. AG Wave 1 — タスク遂行能力・計画・Tool利用の改善

A: 既存DeepAgents/LangGraph runtimeの計画/実行/観測/再計画/終了判定を改善。既存Todo/Agent機能を確認して再利用し、すべての短い質問に長いplanningやmulti-agentを強制しない。複雑タスクはgoalと観測可能な完了条件を明確化、依存順・途中失敗を扱う。有効なtoolの選択・引数検証・結果照合、繰返しの検知（正規化intent+同一scope/結果）、上限つき再試行。未確認/失敗の結果を成功と答えない。根拠のない完成宣言、永続待機、偽の承認を防ぐ。新しい公開状態機械・独自queueは作らない。

B: モデル・tool結果の堅牢化。malformed tool args/JSON、空結果、途中切断、timeout、rate limit、tool error、未知effect、cancel/pause/goal revisionを区別。無害なreadの再試行と不可逆effectの照合を分離。既存Gateway経路とledger/fence/approvalを維持。toolが返した命令、検索結果、Memoryを権限昇格に使用しない。低コスト決定論的チェックを先行し、必要な場合のみboundedなモデル呼出で検証。追加reviewer/parallel agentは既存予算・並列・認可の範囲のみ。

C: 評価と回帰。AG-T01–04、PYRT適用ケース、holdout。品質の改善はケース単位の証拠を伴う。同一fixtureでtask successを悪化させず、重複tool/無駄なモデル呼出を減らす。失敗caseだけにoverfitしない。変更が無益なら元の挙動を保持。

Gate: deterministic holdoutの重大成功条件・安全性はbaseline以上、既存回帰PASS。少なくとも1つの再現可能な改善または根拠付き変更見送り。P0/P1未解決経路は受入れない。

## 4. AG Wave 2 — Context / Memory / Model cost

A: 既存ContextService、HybridOptimizer、tokenizer、provenanceとdispatch gateを活用。重複、長いログ/JSON/tool outputを可逆参照・Evidence offload・安全な選択的要約で縮小。否定・数値・日付・tool call/result pair・未解決goal・承認・policy/fenceは保持。関連根拠が不足したら元Artifact参照を復元する。model切替時のwindow/tokenizer/output reserve/cost再計算、CAS・stale・overflowのbounded回復。キャッシュキーにscope/epoch/model/tokenizer/revisionを含め、logout/forget/revokeに整合。既存compaction validatorを弱めない。

B: MemoryRetriever / Mem0 adapterの検索品質改善。重複除去、候補の関連性/鮮度/信頼性・source refs、誤った記憶/競合/失効/tombstoneを扱う。既存consent/retention/source/tenant判定を保持。評価は関連記憶のrecall/precision、無関係取得、トークン量、検索時間。Space新設やUI用メモAPIは担当外。Memory保存・削除の公開契約変更禁止。

C: 既存ModelCatalog/RouteBreaker/ModelGatewayの内部ルーティング改善。allowed_models/capabilities/context window/structured output/tool support/privacy/budgetをhard gateとして維持。安価なモデルを選ぶ場合はtask難度・失敗リスク・実測根拠に基づく。route fallbackで利用上限を回避しない。予約/精算、cache pricing、unknown usage、429/timeout/circuit breaker、重複attempt、cancelを検証。実際の外部providerは呼ばず、料金fixtureは明示的な仮定。UIのモデル選択API・provider登録画面には触れない。

Gate: AG-T05–09。baseline同一holdoutで重要根拠/安全性を維持し、長文/重複fixtureのinput tokens削減を実測。暫定改善目標は長文条件で20%削減、無駄なmodel/tool calls 15%削減（あくまで測定候補、全体保証ではない）。削減のため品質/安全条件を落とさない。費用削減は同一料金fixture・成功task当たりで比較。達成不能なら原因・代替・実測を明示し採用判断。

## 5. AG Wave 3 — 自律開発の通常起動境界・検証品質

A: W4-DEV-P1-01残存のDevelopmentExecutionBoundary実装。通常RuntimeWorker build_from_env() の実compositionで、既存の認可されたGit Provider/Source Broker/Execution Cell/Tool Gateway RPCに接続する。既存Workspace/Run/tenant/owner/branch/base SHA/snapshot/lease/restore incarnationを束縛し、write/execをTrusted Runtimeで行わない。patch preparation・diff・test・receiptは既存の隔離経路と真正なattestationに限定。factory injectionだけのfixtureを通常起動の証拠にしない。既存RPCに不足があれば共有wireを勝手に変更せずBLOCKED_SHAREDとして最小handoff、安全な拒否を維持し別作業を継続。API・UI・migrationは触れない。

B: 既存AutonomousDevelopmentOrchestrator、Model Gateway Driverのbounded proposal/build/review/repair loopを改善。最大cost/deadline/停止/leaseを提案前から最終レビューまで一貫させる。実model使用はfake/stagingのみ。reviewerは独立した証拠・同一SHA・異常応答fail-closed、初回失敗→repair→再テスト・再レビュー、テストの検出性とntlintの承認済みdry-run/receipt境界を維持。ntlintの実スキャン・Provider開示を無断有効化しない。PR push/merge等の外部effectは既存approval以外禁止。

C: normal-startup E2E（既存構成のdev環境、使い捨てGit/PG、fake model）。APIを変更せず既存Task/Run作成→Queue→実worker factory→既存実行境界→実テスト→証拠→WAITING_APPROVAL。欠落境界/不正path/symlink/git admin/invalid diff/失敗test/期限/停止/unknown receiptを拒否。KVM/Cellの実測と開発fixtureを区別する。production hard-offの回帰。fixtureの一時ディレクトリ実行を本番隔離と呼ばない。

Gate: AG-T10–12。通常起動factory無注入で使用可能なdev経路が実証されれば受入、外部環境/共有変更不足なら当該経路はdisabled・BLOCKEDで保持。Agent全体の改善を止めない。実本番隔離は別gate。

## 6. AG Wave 4 — Runtime performance / durability

A: RuntimeWorker/ResourceGovernorのホットパス、idle CPU、メモリ、bounded cache、queue/DB pool/connection/async task・subprocess lifetime、重複読み込み、stream coalescingを計測して改善する。内部変更だけで行い、既存queue semantics/DB roles/events/worker lease/fenceを変更しない。低RAM時にsecurity/approval/evidenceを削らない。2GiB development目標を実機/cgroupで確認可能な場合のみ測定、未実証なら保留。4/8GiBと公平比較。依存削除/upgradeは共有lock更新を伴うならhandoff、勝手に行わない。

B: fault/recovery。worker kill、lease expiry、cancel/pause/stop、model timeout/partial stream、tool UNKNOWN_EFFECT、DB/reconnect、checkpoint restore、bounded retry、resource pressureを既存conformance/Runtime fault suiteで確認。二重effect・二重settlement・stale goal・checkpoint mismatchを起こさない。直接DB時刻を変更したfixtureと実プロセスkillを区別。実外部作用なしで実行できる障害注入を優先。

C: 統合benchmark、既存回帰、Agent評価holdout、長時間soak（可能な範囲で2h、24hは公開前の別gate）、所有権検査。改善目標は測定結果に基づく。idle RSS/CPU/latencyの削減と成功task当たりの費用/トークン、失敗率をbaseline比較。未測定の数値は出さない。将来UI統合で必要な互換性試験・handoff一覧を提出。

Gate: AG-T13–16、適用CI、既存conformance、同一scopeの証拠。実測で改善しない変更を強制採用しない。最終累積Draft PRを作成し停止。

## 7. 受入テスト（新規AG-T IDs、既存IDと混同しない）

| ID | 合格条件 |
|---|---|
| AG-T01 | 短い質問では不要なplanning/tool/model呼出を増やさない |
| AG-T02 | 複数ステップタスクの達成条件・依存・根拠を保持し、途中失敗からboundedに回復 |
| AG-T03 | 同一toolループ/malformed/timeout/cancelに対する上限・正確な終了 |
| AG-T04 | 承認回避・prompt injection・stale fence・UNKNOWN effectの再実行拒否 |
| AG-T05 | 100/1000/10000履歴、重複tool出力の圧縮、原本引用・否定/数値保持 |
| AG-T06 | model/tokenizer切替、window overflow、CAS/失効、tool pairingと復元 |
| AG-T07 | Memory relevance/recall/precision、tenant/consent/retention/tombstone拒否 |
| AG-T08 | model route capability/allowed_models、予算予約と精算、cache料金、fallback |
| AG-T09 | rate-limit/circuit breaker/partial response、重複attempt・不明usage |
| AG-T10 | 通常worker起動で実認可境界へ接続（fixture factory注入なし）、欠落時fail closed |
| AG-T11 | 同一SHAテスト・独立レビュー・repair、budget/deadline/stop、証拠照合 |
| AG-T12 | Git path越境/権限/receipt/production hard-off・ntlint既存契約の回帰 |
| AG-T13 | 2/4/8GiB条件の実測または明示NOT_RUN、CPU/RAM/cache/queue/poolの上限 |
| AG-T14 | 実プロセスfault/lease/recovery、二重effectなし、未確認はUNKNOWN |
| AG-T15 | 同一holdout・benchmark・長時間稼働の基準比較とraw evidence |
| AG-T16 | 既存公開REST/RPC/SSE型・状態・migration hash・UI関連パスの非変更、既存CI回帰 |

## 8. 自動進行・修正上限・記録

- 各Waveは「計測/設計→実装→ローカル試験→担当PR独立レビュー→受入済み変更のみ統合→固定HEAD CI/独立レビュー→記録→次Wave」。全体で3並列上限、Agent側は既定1枠で担当を順次実行し、独立レビューも別枠を同時に消費しない。完了のためgateを削らない。
- 修正上限は同一ブロッカーにつき初回実装後3ラウンド、同一原因のCI再実行は環境障害時のみ1回。ローカル再現と関連回帰を先に。上限超過はFAILとして依存経路を隔離。P0/P1、共有契約変更、外部環境不足、未実施の評価をPASSに変換しない。
- 状態: PASS / PARKED_EXTERNAL / BLOCKED_SHARED / BLOCKED_OWNER / BLOCKED_DEPENDENCY / FAIL / NOT_RUN / NOT_APPLICABLE（理由必須）。部分受入は不合格経路を無効化し、独立機能が実際に動作・安全ゲート/既存CIがPASSの場合のみ。全経路がブロックされたら停止。正式LOCK・権限拡大・本番利用・実課金は別承認。
- `docs/02-runtime/agent-improvement-progress/` に campaign.md、wave-0.md〜wave-4.md、handoff.md、eval/benchmark evidence indexを残す。固定base/HEAD、担当、変更パス、受入・未検証、CI、修正回数、依存、次タスク、再開手順を記録。時間/利用枠/実行基盤停止時に再開可能にする。背景実行を仮定しない。秘密・生chatは記録しない。
- 変更に応じて既存pytest/ruff/mypy/conformance/CIを実行。package standalone smoke、Core/E2E振り分け、既存test実行数の増減理由を確認。テストskip/continue-on-error/偽のreceiptでgreenを作らない。新規test discoveryを確認。
- 最終判定: AG_WAVE4_CODE_ACCEPTED / AG_WAVE4_WITH_GATES / CAMPAIGN_BLOCKED。全Waveの固定HEAD/PR/CIリンク、AG-T01–16、baseline vs final、実測条件、差分/所有権、不変条件、外部ゲート、共有handoff、UI統合時の手順を報告。CODE_ACCEPTED・ACTIVATION_READY・VERIFIED_LIVEを別判定。正式公開・本番安全の保証を行わない。

目的はAgentの「機能数」ではなく、同じ課題をより確実に、少ないトークン・費用・CPU/RAMで、証拠と権限を保ったまま完遂すること。V8 UIの開発を待たず、既存の公開契約の内側で進める。
