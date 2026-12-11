# ADR-045: Kanaria Native ASR および CPU 効率重視の音声処理アーキテクチャ

- **ステータス**: Accepted（Draft PR `#175` / R11 本番統合完了）
- **対象コミット (HEAD)**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **基準コミット (Base SHA / `origin/main` PR `#172` マージ後)**: `6543ca616085341728547f4cae7e5ae559479335`
- **決定日**: `2026-12-11`

## 1. 背景 (Context)

`aiagent-md` のセルフホスト環境および低リソース CPU サーバー（1〜4 vCPU / 2〜8 GiB RAM、GPU なし）において、日本語の音声・動画文字起こしおよび発話単位のリアルタイム音声入力を、外部クラウド API への強制送信なしにローカル完結で提供する必要がある。

既存の `aiagent-multimodal` には ASR 機能が存在せず、導入および本番統合（R11）にあたっては以下を同時に満たす設計が求められた。

1. **Python-first 整合性と標準 API 軽量性**: 既存の Python バックエンド・CI・パッケージ管理 (`uv`) と自然に統合され、標準 `api` コンテナに `numpy` や `onnxruntime` を強制導入しないこと（PEP 562 遅延エクスポート＋ゼロ事前 import）。
2. **プロセス隔離と認証付き RPC 経路**: 本番構成では Product API から独立した **dedicated Python ASR worker** (`asr-worker`) へ HMAC-SHA256 認証付き内部 RPC で推論を委譲し、API プロセスのメモリ・CPU を隔離すること。ワーカーモード時はインプロセスへの暗黙フォールバックを禁止し、`WORKER_UNAVAILABLE` で fail-closed とすること。
3. **低リソース CPU での安定稼働**: GPU / CUDA / PyTorch を使わず、ピーク RSS を抑えつつ実用的なリアルタイム率 (RTF < 0.1) で動作し、長尺音声 (60 分以上) や連続 100 回推論でも O(1) メモリかつリークゼロで処理できること。
4. **プライバシーとセキュリティ**: ローカル処理で完結し、明示的許可 (`allow_external_fallback=True`) なしに外部クラウド ASR へ暗黙フォールバックしないこと。モデルダウンロード時の SSRF・改ざん・パストラバーサル、および転写テキスト経由のプロンプトインジェクションを防止すること。

## 2. 検討した 5 つのランタイム選択肢

| 選択肢 | 概要 | メリット | デメリット / リスク | 判定 |
| :--- | :--- | :--- | :--- | :--- |
| **案 1: Python + ONNX Runtime（専用 Python ASR ワーカー RPC + 開発用インプロセス切替）** | `aiagent-multimodal[asr]` に `onnxruntime` (CPU) + Pure-NumPy Kaldi Fbank + `SharedSileroVadModel` (Silero VAD v6.3 ONNX) を統合し、本番は認証付き HMAC-SHA256 RPC 経由で **isolated ASR worker service** (`asr-worker`) へ委譲、開発/テスト時は `execution_mode=in_process` も選択可能 | 既存 Python 基盤と完全統合、標準 API は `numpy`/`onnxruntime` 未 import（ゼロ追加依存）、ORT `SessionOptions` の非対称制御と `malloc_trim(0)` が容易、API とワーカーの障害・メモリ隔離を実現 | 内部 RPC・チャンク転送・スプール容量制御・11 段階アドミッション制御の設計が必要 | **採用** |
| **案 2: Rust + ONNX Runtime（新規 Rust ASR クレート）** | バックエンド用に Rust 製 ASR バイナリを新設し IPC 連携 | 高速なネイティブ Fbank / 探索ループ | バックエンドの Python-first 原則に反し、ビルド・CI・デプロイの複雑度と保守コストが急増 | 不採用 |
| **案 3: `sherpa-onnx` ラッパー採用** | `k2-fsa/sherpa-onnx` Python バインディング経由で RNN-T 推論を実行 | 高機能な既製 C++ 実装 | Kanaria 固有の初期コンテキスト `(-1, 0)` や非対称メモリ・アリーナ制御の自由度が低く、追加ネイティブ依存が増える | 不採用 |
| **案 4: 独立 Rust ワーカー専用構成** | ASR 処理全体を専用 Rust デーモンに分離 | プロセス隔離によるメモリ分離 | 追加ツールチェーンおよび別プロトコル管理が増えてセルフホスト構成が重くなる | 不採用 |
| **案 5: 既存 Python 汎用ワーカーへの常駐組み込み** | 既存プロセス起動時にモデルを常時ロードして待機 | 呼び出しレイテンシが最小 | ASR 未使用時でも ~410 MiB の RSS を常時消費し、低メモリ環境を圧迫する | 不採用 |

## 3. 決定事項 (Decision)

案 1 を採用し、R11 を経て以下の設計原則を標準化する。

1. **Product API → Isolated ASR Worker Service の認証付き RPC アーキテクチャ**:
   - `aiagent_core.rpc.RpcServer` / `RpcClient` を基盤とした HMAC-SHA256 認証付き内部 RPC（19 個の `asr.*` メソッド、1 MiB チャンク分割アップロード、`tcp:asr-worker:9110`）を実装する。
   - `execution_mode == "worker"` 時（Compose オーバーレイ既定）はすべての ASR 操作を `RemoteAsrClient` 経由でワーカーへ委譲し、ワーカー障害・未設定・認証失敗時は **一切インプロセスへフォールバックせず** `AsrErrorCode.WORKER_UNAVAILABLE` (HTTP 503) で fail-closed とする。
   - 標準 API パッケージ (`aiagent_api.asr_routes`) および `aiagent_multimodal.asr` パッケージ (`__init__.py` の PEP 562 遅延エクスポート、`rpc_client.py`) はモジュールトップレベルで `numpy` / `onnxruntime` を一切 import しない。
2. **共有 VAD モデル (`SharedSileroVadModel`) + ストリーム隔離 (`SileroVadSession`) と非ブロッキング実行**:
   - Silero VAD v6.3 ONNX セッションを単一の `SharedSileroVadModel` で共有ロードし、各ジョブおよびリアルタイムセッションごとに独立状態を持つ `SileroVadSession` を生成する（`owns_vad=True` による確実な参照解放・`delete_model` 互換性確保）。
   - VAD 推論・モデルロード・ディスク I/O・アップロードチャンク書込はすべて専用スレッドプール (`asyncio.to_thread` / 実行エグゼキュータ) へオフロードし、asyncio イベントループをブロックしない。
3. **11 段階アドミッション制御 (`AsrAdmissionController`) と実非同期ジョブ / SSE**:
   - グローバル / テナント / ユーザー別同時ジョブ上限、同時アップロード数、スプール総バイト数（開始時事前予約 + 完了後解放）、FFmpeg 同時プロセス数、VAD 同時実行数、リアルタイムセッション上限、チケット発行レート/ストア上限、結果キャッシュバイト上限を一元制御する。
   - `POST /v1/asr/jobs` (HTTP 202) + `GET /v1/asr/jobs/{job_id}` + `GET /v1/asr/jobs/{job_id}/events` (SSE) + `POST /v1/asr/jobs/{job_id}/cancel` により、長尺音声・動画を非同期処理し協調キャンセルできる。
4. **非対称スレッド予算・メモリ最適化・ライフサイクル管理**:
   - `LOW_RESOURCE`（既定）では `encoder_threads=1`, `decoder_threads=1`, `joiner_threads=1`, `inter_op_threads=1`、`enable_cpu_mem_arena=False`、`enable_mem_pattern=False` を採用し、cgroup v1/v2 クォータに基づく `encoder_threads * max_concurrency <= effective_cpu_count()` 自動クランプを行う。
   - 遅延ロード + アイドルアンロード（既定 120 秒）+ `gc.collect()` + `malloc_trim(0)`（Docker 環境では `MALLOC_ARENA_MAX=2` 併用）により、アイドル時・アンロード時のメモリを OS へ返還する。
   - FastAPI `lifespan` と統合した API シャットダウン、およびワーカー側の 9 ステップ・グレースフルシャットダウン（RPC 受付停止 → アクティブジョブ排他キャンセル → リアルタイムセッション終了 → `TranscriptionService` 終了 → `SharedSileroVadModel` アンロード → Kanaria アンロード → スケジューラ終了 → スプール削除 → 未終端ジョブ確定）を実装する。
5. **厳格なローカル優先とプロンプトインジェクション境界**:
   - 日本語 (`ja`, `ja-JP`) の既定プロバイダは `"kanaria"` とし、`allow_external_fallback=False`（既定）時は外部クラウドプロバイダへの暗黙フォールバックを `EXTERNAL_FALLBACK_FORBIDDEN` で拒否する。
   - すべての文字起こし出力に `untrusted_data=True` / `untrustedData: True` および `<untrusted_asr_transcript>` フレーミングを付与し、メモリ保存は明示同意ゲート付きとする。

## 4. 結果とリスク (Consequences & Risks)

### メリット
- マルチプロセス API → HMAC-SHA256 RPC → dedicated Python ASR worker 実測で、API プロセスは全フェーズを通じて `"onnxruntime" in sys.modules == False`、RSS `45.91〜47.43 MiB` を維持し、RPC 輸送オーバーヘッドは `+62 ms` (`+10.8%`) に抑制された。
- GPU なしの 2 vCPU 環境でウォーム RTF `0.0419`〜`0.0710`（1 vCPU `taskset -c 0` でも `0.0449`〜`0.0822`）、長尺 OGG (`391.94 s`) RTF `0.0555`、100 回連続実 VAD+ASR ソーク試験で RSS ドリフト `+0.00 MiB` (`528.75 MiB` 一定) および `shared_vad.active_sessions == 0` を達成。
- 既存マルチモーダル機能・DB マイグレーション・クライアントコードへの破壊的影響ゼロ。

### 既知の制約・リスクと緩和策
- **ORT `session.run()` の非プリエンプティブ性**: C++ 実行中の即時割り込みは不可。緩和策として、VAD で発話長を 25 秒上限（ハード上限 55 秒）に分割し、キュー段階の即時キャンセル、フレーム間チェック、および `CANCELLING`/キャンセル済ジョブの `COMPLETED` コミット防止を実装した。
- **初回ダウンロード遅延**: モデル重み (~275.82 MiB) はイメージに同梱しないため、初回利用時にダウンロードが必要。エアギャップ環境向けには事前キャッシュ配置手順と動的 `offline_mode` 切替（進行中ダウンロード中断＋ロールバック対応）を提供する。
- **対応言語の限定**: Kanaria v1.0 は日本語専用。多言語対応は `AsrProviderRegistry` 経由で将来プロバイダを追加可能な契約として分離している。
