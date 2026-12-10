# Kanaria Native ASR 実装仕様書

- **検証対象コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **基準コミット (Base SHA)**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

本仕様書は `HEAD` (`231821316df7fc23571a1a32e9893a7d068217d3`) の実コードと 1 対 1 で照合した実装仕様である。

## 1. モジュール構成

### 1.1 `backend/packages/multimodal/src/aiagent_multimodal/asr/`

| ファイル | 主な公開シンボル | 責務 |
| :--- | :--- | :--- |
| `__init__.py` | 40 シンボル再エクスポート | パッケージ公開 API（トップレベル `onnxruntime` import ゼロ） |
| `contracts.py` | `AsrProviderKind`, `AsrDecodingMode`, `AsrPrecision`, `AsrJobPriority`, `AsrJobState`, `AsrErrorCode`, `AsrError`, `AsrCapabilityDescriptor`, `TranscriptionSegment`, `TranscriptionProgress`, `TranscriptionRequest`, `TranscriptionResult`, `CancellationToken`, `AsrProvider`, `AsrProviderRegistry` | 共通データ契約、20 種の構造化エラーコード、スレッド安全な協調キャンセル、プロバイダルーティング方針 |
| `config.py` | `AsrResourcePreset`, `detect_cgroup_cpu_limit`, `effective_cpu_count`, `AsrConfig` | `LOW_RESOURCE` / `BALANCED` / `QUALITY` プリセット、cgroup v2/v1 CPU 制限検出、環境変数読込 (`AIAGENT_ASR_*` + `AIAGENT_ASR_MODEL_DIR` エイリアス)、CFS オーバーサブスクリプション防止クランプ |
| `fbank.py` | `KaldiFbankExtractor` | Pure-NumPy Kaldi 80 次元ログメルフィルタバンク抽出（`snip_edges=False` 反射パディング、直流除去、`0.97` プリエンファシス、float64->float32 Povey 窓、512 点 rFFT、CMVN なし、NaN/Inf 拒否） |
| `model_manager.py` | `PINNED_MODELS`, `ModelFileSpec`, `ModelManifest`, `ModelVerificationResult`, `AsrModelManager`, `validate_download_url`, `is_allowed_download_host`, `compute_sha256` | SHA-256 固定マニフェスト管理、HTTPS+ホスト許可リスト+パブリック IP SSRF 検証（リダイレクト含む）、パストラバーサル防止、スレッド再入対応 `RLock`+`fcntl.flock`、64 MiB ディスク空き確認、`.part` レジュームダウンロード + 原子置換、参照カウントによる使用中削除保護 |
| `kanaria.py` | `KANARIA_PROVIDER_ID`, `PredictorCache`, `KanariaAsrProvider` | 遅延 `onnxruntime` import、非対称 ORT `SessionOptions`、`tokens.txt` (5,238 語彙・特殊トークン) & `model.json` (`vocab_size`/`blank_id`/I/O 名/静的次元) 検証、初期コンテキスト `(-1, 0)` Greedy/Beam 探索、無音・短音声 (`<9` フレーム時 `warnings=("audio_too_short",)`) 高速パス、`unload()` 時の `gc.collect()` + `malloc_trim(0)` |
| `scheduler.py` | `AsrInferenceScheduler` | 単一共有プロバイダ管理、上限付き優先度キュー (`INTERACTIVE` > `BATCH`、3:1 飢餓防止フェアネス)、同時実行セマフォ、遅延ロード、アイドル自動アンロード、即時キューキャンセル・タイムアウト重複計上防止・`BaseException` 時のメトリクス保護 |
| `vad.py` | `VadBackend`, `SileroVadOnnx`, `EnergyVad`, `VadUtterance`, `VadSegmenter` | Silero VAD v6.3 ONNX（テンソル名厳密検証、推論後バリデーション＋原子状態更新、アリーナ無効、`malloc_trim(0)`）、エネルギー VAD フォールバック、512 サンプル未満バッファ (`_pending_pcm`) と前方進行保証付き強制分割 (`_force_split`) |
| `preprocessor.py` | `AudioStreamInfo`, `MediaProbeInfo`, `validate_media_path`, `probe_media`, `resample_linear_f32`, `stream_pcm_16k_mono` | パストラバーサル・先頭ハイフン・非通常ファイル検証、16 kHz WAV 純粋 Python デコード、非 16 kHz WAV / 圧縮音声 / 動画の FFmpeg `swresample` ストリーミング（daemon stderr ドレイン 4 KiB、`selectors` 0.1 秒ポーリング、NaN/Inf 検証、0 サンプル拒否） |
| `service.py` | `AsrJobRecord`, `TranscriptionService`, `FrameAnnotation`, `AnnotatedTranscriptSegment`, `VideoTranscriptionResult`, `VideoTranscriptionService` | O(1) ストリーミング文字起こし、ファイルハッシュ重複排除キャッシュ、進捗コールバック、テナント/ユーザー別ジョブ隔離 (`get_job`, `cancel_job`)、動画無音トラック安全処理 (`has_audio_track=False`) とタイムスタンプ重複による `FrameAnnotation` 整列 |
| `realtime.py` | `RealtimeEventKind`, `RealtimeAsrEvent`, `RealtimeAsrSession`, `RealtimeAsrSessionManager` | 発話完了単位 (`mode="utterance_final"`) のリアルタイム文字起こし、上限バッファによる `BACKPRESSURE`、`epoch` 更新/クローズ後の遅延結果破棄、`(tenant_id, user_id, session_id)` 完全隔離、`finish()` フラッシュ |
| `agent_bridge.py` | `format_timestamp_ms`, `format_citation`, `format_transcript_for_agent`, `query_transcript_segments`, `to_memory_chunks` | `untrustedData=True` および `[MM:SS-MM:SS]` 引用付き Agent 向け整形、時間範囲/キーワード検索、テナントタグ付きメモリチャンク生成 |
| `observability.py` | `get_process_rss_mb`, `AsrMetrics` | `/proc/self/status` `VmRSS`（`resource.getrusage` フォールバック）および PII/音声/文字起こし本文を含まない数値・列挙型のみの運用メトリクススナップショット |
| `worker.py` | `AsrWorkerRuntime`, `main` | スタンドアロン HTTP ワーカー (`python -m aiagent_multimodal.asr.worker`)、`/healthz`・`/readyz`・`/metrics` 提供、`AIAGENT_ASR_HOST`/`PORT` フォールバック、シグナル駆動の単一イベントループ安全終了 |

### 1.2 API ルーター (`backend/packages/api/src/aiagent_api/asr_routes.py`)

`build_asr_router(scope, container=None)` がプレフィックス `/v1/asr` で以下の 13 エンドポイントを公開する（`app.py` へマウント済み）。

| メソッド & パス | 機能概要 |
| :--- | :--- |
| `GET /v1/asr/capabilities` | 有効状態、日本語既定プロバイダ (`"kanaria"`)、登録済みプロバイダの能力一覧を返却 |
| `GET /v1/asr/health` | モデル未ダウンロードでも HTTP 200 (`status="model_not_downloaded"` / `"ready"` / `"disabled"`) を返すヘルスチェック |
| `GET /v1/asr/metrics` | `AsrMetrics.snapshot()`（ゼロ PII 運用メトリクス）を返却 |
| `GET /v1/asr/config` | 公開可能な現在設定 (`AsrConfig.to_public_dict()`) を返却 |
| `PATCH /v1/asr/config` | 許可されたランタイム設定（プリセット、デコードモード、ビーム幅、VAD 閾値等）を検証・更新 |
| `GET /v1/asr/models` | 固定マニフェスト対象モデルのインストール・参照カウント状況を返却 |
| `POST /v1/asr/models/{model_id}/download` | 指定モデルの検証付きダウンロード (`ensure_model`) を実行 |
| `DELETE /v1/asr/models/{model_id}` | 使用中でないモデルキャッシュを削除（使用中は `PERMISSION_DENIED`） |
| `POST /v1/asr/transcriptions` | マルチパート音声/動画アップロードを文字起こし（`jobId`, `untrustedData=True`, `segments`, `agentPayload` を返却） |
| `GET /v1/asr/transcriptions/{job_id}` | 呼び出し元の `(tenant_id, user_id)` に一致するジョブ状態・結果を返却（他テナントは `404`） |
| `POST /v1/asr/transcriptions/{job_id}/cancel` | 呼び出し元所有ジョブの協調キャンセルを要求（他テナントは `404`） |
| `POST /v1/asr/realtime/ticket` | WebSocket 接続用の短期・単回利用リアルタイムチケットを発行 |
| `WS /v1/asr/realtime` | 16 kHz PCM バイナリフレームおよび制御 JSON (`finish`, `reset`, `close`) を受け取り、`session_started` / `speech_started` / `speech_ended` / `utterance_final` / `backpressure` / `epoch_reset` を配信 |

## 2. エラーコード体系 (`AsrErrorCode`)

全 20 コードを構造化例外 `AsrError(code, message, retryable, details)` として統一し、API 層で適切な HTTP ステータスへ変換する。

- モデル・ストレージ系: `MODEL_NOT_FOUND`, `MODEL_CORRUPT`, `OFFLINE_MODEL_MISSING`, `DISK_FULL`, `DEPENDENCY_MISSING`, `PERMISSION_DENIED`
- 入力・言語系: `INVALID_AUDIO`, `AUDIO_TOO_SHORT`, `AUDIO_TOO_LONG`, `UNSUPPORTED_FORMAT`, `UNSUPPORTED_LANGUAGE`
- 実行制御系: `QUEUE_FULL`, `TIMEOUT`, `CANCELLED`, `OUT_OF_MEMORY`, `INFERENCE_FAILED`, `PROVIDER_UNAVAILABLE`
- セキュリティ・ポリシー系: `EXTERNAL_FALLBACK_FORBIDDEN`, `SSRF_BLOCKED`, `PATH_TRAVERSAL`

## 3. エンドツーエンドデータフロー

1. **音声/動画ファイル入力 (`TranscriptionService` / `VideoTranscriptionService`)**:
   - `validate_media_path` -> `probe_media`（動画時は音声トラック有無確認、無音なら `has_audio_track=False` で正常終了）-> `stream_pcm_16k_mono`（512 サンプル単位の O(1) ストリーミング）-> `VadSegmenter`（Silero VAD v6.3 または EnergyVad）-> 発話チャンクごとに `AsrInferenceScheduler.submit()` -> `KanariaAsrProvider.transcribe()`（`KaldiFbankExtractor` -> ONNX Encoder -> RNN-T Decoder/Joiner）-> タイムスタンプ整列 & `untrusted_data=True` 付与。
2. **リアルタイム入力 (`RealtimeAsrSessionManager`)**:
   - PCM フレーム受信 -> バッファ上限検査（超過時 `BACKPRESSURE`）-> `VadSegmenter` -> 発話終了または `finish()` 時に `AsrInferenceScheduler.submit()` -> `epoch` 一致確認後 `utterance_final` を送信（不一致時は破棄）。
