# ADR-045: Kanaria Native ASR および CPU 効率重視の音声処理アーキテクチャ

- **ステータス**: Accepted（Draft PR `#175`）
- **対象コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **基準コミット (Base SHA)**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **決定日**: `2026-12-11`

## 1. 背景 (Context)

`aiagent-md` のセルフホスト環境および低リソース CPU サーバー（1〜4 vCPU / 2〜8 GiB RAM、GPU なし）において、日本語の音声・動画文字起こしおよび発話単位のリアルタイム音声入力を、外部クラウド API への強制送信なしにローカル完結で提供する必要がある。

既存の `aiagent-multimodal` には ASR 機能が存在せず、導入にあたっては以下を同時に満たす設計が求められた。

1. **Python-first 整合性**: 既存の Python バックエンド・CI・パッケージ管理 (`uv`) と自然に統合され、ASR 無効時のオーバーヘッドがゼロであること。
2. **低リソース CPU での安定稼働**: GPU / CUDA / PyTorch を使わず、ピーク RSS を抑えつつ実用的なリアルタイム率 (RTF < 0.1) で動作し、長尺音声 (60 分以上) でも O(1) メモリで処理できること。
3. **プライバシーとセキュリティ**: ローカル処理で完結し、明示的許可 (`allow_external_fallback=True`) なしに外部クラウド ASR へ暗黙フォールバックしないこと。モデルダウンロード時の SSRF・改ざん・パストラバーサルを防止すること。

## 2. 検討した 5 つのランタイム選択肢

| 選択肢 | 概要 | メリット | デメリット / リスク | 判定 |
| :--- | :--- | :--- | :--- | :--- |
| **案 1: Python + ONNX Runtime（インプロセス + 専用 Python ASR ワーカー選択可）** | `aiagent-multimodal[asr]` に `onnxruntime` (CPU) + Pure-NumPy Kaldi Fbank + Silero VAD v6.3 ONNX を統合し、必要に応じて独立 Python ワーカーコンテナとしても起動可能 | 既存 Python 基盤と完全統合、遅延 import で無効時コスト 0、ORT `SessionOptions` の非対称制御と `malloc_trim(0)` が容易、依存が最小 | 長時間推論時の CPU 競合を避けるためスケジューラとスレッド制御が必須 | **採用** |
| **案 2: Rust + ONNX Runtime（新規 Rust ASR クレート）** | バックエンド用に Rust 製 ASR バイナリを新設し IPC 連携 | 高速なネイティブ Fbank / 探索ループ | バックエンドの Python-first 原則に反し、ビルド・CI・デプロイの複雑度と保守コストが急増 | 不採用 |
| **案 3: `sherpa-onnx` ラッパー採用** | `k2-fsa/sherpa-onnx` Python バインディング経由で RNN-T 推論を実行 | 高機能な既製 C++ 実装 | Kanaria 固有の初期コンテキスト `(-1, 0)` や非対称メモリ・アリーナ制御の自由度が低く、追加ネイティブ依存が増える | 不採用 |
| **案 4: 独立 Rust ワーカー専用構成** | ASR 処理全体を専用 Rust デーモンに分離 | プロセス隔離によるメモリ分離 | 追加ツールチェーンおよび別プロトコル管理が増えてセルフホスト構成が重くなる | 不採用 |
| **案 5: 既存 Python 汎用ワーカーへの常駐組み込み** | 既存プロセス起動時にモデルを常時ロードして待機 | 呼び出しレイテンシが最小 | ASR 未使用時でも ~410 MiB の RSS を常時消費し、低メモリ環境を圧迫する | 不採用 |

## 3. 決定事項 (Decision)

案 1 を採用し、以下の設計原則を標準化する。

1. **推論スタック**:
   - Python-first の `onnxruntime` (`CPUExecutionProvider`) + Pure-NumPy `KaldiFbankExtractor` + `SileroVadOnnx` (v6.3) + `FFmpeg` ストリーミングパイプ (`pipe:1` / `f32le`) を中核とする。
   - `onnxruntime` はオプショナル extra (`aiagent-multimodal[asr]`) とし、モジュールトップレベルでの import を禁止する（遅延 import）。
   - 隔離運用が必要なセルフホスト環境向けに、オプションの専用 Python ASR ワーカーコンテナ (`deploy/docker/Dockerfile.asr`, `deploy/compose/compose.asr.yaml`) を提供する。
2. **非対称スレッド予算と CFS オーバーサブスクリプション防止**:
   - 2 vCPU 環境の実測結果に基づき、`LOW_RESOURCE`（既定）では `encoder_threads=1`、`decoder_threads=1`、`joiner_threads=1`、`inter_op_threads=1`、VAD スレッド `1` を採用する。
   - `config.py` にて `encoder_threads * max_concurrency <= max(1, effective_cpu_count())` を自動クランプし、コンテナ cgroup CPU 制限下での CFS スロットリングを防止する。
3. **メモリ最適化 (`enable_cpu_mem_arena=False` + `malloc_trim(0)`)**:
   - `LOW_RESOURCE` / `BALANCED` ではエンコーダ・デコーダ・ジョイナ・Silero VAD すべてで `enable_cpu_mem_arena=False`, `enable_mem_pattern=False` を既定とする。
   - `unload()` 時に参照カウント解放と `gc.collect()` に加え、Linux 環境でベストエフォートの `libc.so.6` `malloc_trim(0)` を呼び出し、glibc ヒープアリーナを OS に返還する（Docker 環境では `MALLOC_ARENA_MAX=2` も併用）。
4. **遅延ロード (Lazy Load) + アイドルアンロード (Idle Unload)**:
   - 起動時にモデルを自動ダウンロード・自動ロードしない。初回推論時にロードし、無通信が `idle_unload_seconds`（既定 120 秒）続いた時点で自動アンロードする。
5. **厳格なローカル優先と暗黙フォールバック禁止**:
   - 日本語 (`ja`, `ja-JP`) の既定プロバイダは `"kanaria"` とし、他言語を Kanaria へ誤ルーティングしない。
   - `allow_external_fallback=False`（既定）のとき、外部クラウドプロバイダへの暗黙フォールバックを `EXTERNAL_FALLBACK_FORBIDDEN` で明確に拒否する。
   - すべての文字起こし出力に `untrusted_data=True` を付与し、プロンプトインジェクション境界を明示する。

## 4. 結果とリスク (Consequences & Risks)

### メリット
- GPU なしの 2 vCPU 環境で RTF `0.0485`〜`0.0971`、60 分連続処理で RSS 増加 `+0.20 MiB` (+0.04%)、アンロード後 RSS `74.20 MiB`（352.77 MiB 回収）を達成。
- 既存マルチモーダル機能・DB マイグレーション・クライアントコードへの影響ゼロ。

### 既知の制約・リスクと緩和策
- **ORT `session.run()` の非プリエンプティブ性**: C++ 実行中の即時割り込みは不可。緩和策として、VAD で発話長を 25 秒上限（ハード上限 55 秒）に分割し、キュー段階の即時キャンセル、フレーム間チェック、および遅延結果の確実な破棄を実装した。
- **初回ダウンロード遅延**: モデル重み (~276 MiB) はイメージに同梱しないため、初回利用時にダウンロードが必要。オフライン環境向けには事前キャッシュ配置手順 (`04-model-manifest.md`) を提供する。
- **対応言語の限定**: Kanaria v1.0 は日本語専用。多言語対応は `AsrProviderRegistry` 経由で将来プロバイダを追加可能な契約として分離している。
