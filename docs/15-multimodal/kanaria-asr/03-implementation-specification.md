# Kanaria Native ASR 実装仕様書

- **検証対象コミット (HEAD)**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **基準コミット (Base SHA / `origin/main` PR `#172` マージ後)**: `6543ca616085341728547f4cae7e5ae559479335`
- **関連 PR**: `#175`
- **更新日**: `2026-12-11`

本仕様書は R11 完了時点 (`HEAD`: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`) の実コードと 1 対 1 で照合した実装仕様である。

## 1. モジュール構成

### 1.1 `backend/packages/multimodal/src/aiagent_multimodal/asr/`

| ファイル | 主な公開シンボル | 責務 |
| :--- | :--- | :--- |
| `__init__.py` | PEP 562 `__getattr__` 遅延エクスポート | パッケージ公開 API。トップレベルで `numpy` / `onnxruntime` を一切 import せず、軽量モジュール (`contracts`, `config`, `observability`, `rpc_client`, `admission`, `agent_bridge`) と重量推論モジュールを分離 |
| `contracts.py` | `AsrProviderKind`, `AsrDecodingMode`, `AsrPrecision`, `AsrJobPriority`, `AsrJobState`, `AsrErrorCode`, `AsrError`, `ConfigGenerationState`, `AsrCapabilityDescriptor`, `TranscriptionSegment`, `TranscriptionProgress`, `TranscriptionRequest`, `TranscriptionResult`, `CancellationToken`, `AsrProvider`, `AsrProviderRegistry` | 共通データ契約、24 種の構造化エラーコード、9 状態のジョブライフサイクル (`accepted`→`preprocessing`→`queued`→`running`→`cancelling`/`completed`/`cancelled`/`failed`/`expired`)、外部露出向けサニタイズ (`to_public_dict()`)、協調キャンセル、プロバイダルーティング |
| `config.py` | `AsrResourcePreset`, `DYNAMIC_CONFIG_FIELDS`, `RELOAD_CONFIG_FIELDS`, `RESTART_REQUIRED_FIELDS`, `PERSISTABLE_OVERRIDE_FIELDS`, `detect_cgroup_cpu_limit`, `effective_cpu_count`, `load_runtime_overrides`, `save_runtime_overrides`, `AsrConfig` | `LOW_RESOURCE` / `BALANCED` / `QUALITY` プリセット、cgroup v2/v1 CPU 制限検出、環境変数読込 (`AIAGENT_ASR_*` + `AIAGENT_ASR_MODEL_DIR` エイリアス)、実行モード (`worker` / `in_process`)、動的/リロード/再起動必須フィールド分類、永続オーバーライド JSON の起動時ロード (`load_runtime_overrides`)・原子保存 (`save_runtime_overrides`) |
| `admission.py` | `AsrAdmissionLimits`, `AsrAdmissionController` | 11 段階のリソース・アドミッション制御（グローバル/テナント/ユーザー別同時ジョブ上限、同時アップロード数、スプールバイト予約・解放、FFmpeg 同時プロセス数、VAD 同時実行数、グローバル/テナント/ユーザー別リアルタイムセッション数、WS チケット発行レート/ストア上限、結果キャッシュバイト追跡）および動的 `apply_config()` |
| `rpc_client.py` | `RemoteAsrClient`, `load_rpc_key_from_env`, `DEFAULT_UPLOAD_CHUNK_BYTES` (1 MiB) | Pure-Python（`numpy`/`onnxruntime` ゼロ依存）HMAC-SHA256 認証付き非同期 RPC クライアント。`aiagent_core.rpc.RpcClient` をラップし、19 種 `asr.*` RPC 呼び出し、1 MiB チャンク分割アップロード (`upload_begin`/`upload_chunk`/`upload_abort`)、同期ポーリング (`transcribe_sync`)、必須非空 `user_id` 付きリアルタイム RPC (`rt_open`/`rt_push`/`rt_reset`/`rt_finish`/`rt_close`)、fail-closed エラー変換 (`WORKER_UNAVAILABLE`) を提供 |
| `worker.py` | `AsrWorkerRuntime`, `main` | 独立した **dedicated Python ASR worker** (`python -m aiagent_multimodal.asr.worker`)。`aiagent_core.rpc.RpcServer` (`tcp:0.0.0.0:9110`, caller `"api"`) で 19 個の `asr.*` メソッドを提供し、ローカル HTTP プローブ (`127.0.0.1:9111` `/healthz`, `/readyz`, `/metrics`) を併設。単一 `AsrAdmissionController`・単一 `SharedSileroVadModel`・起動時 `load_runtime_overrides` 復元・事前スプール予約＋`asyncio.to_thread` チャンク書込・終端ジョブ上限/バイト上限エビクション・キャンセル競合防止・9 ステップ安全終了を実装 |
| `fbank.py` | `KaldiFbankExtractor` | Pure-NumPy Kaldi 80 次元ログメルフィルタバンク抽出（`snip_edges=False` 反射パディング、直流除去、`0.97` プリエンファシス、float64→float32 Povey 窓、512 点 rFFT、CMVN なし、NaN/Inf 拒否） |
| `model_manager.py` | `PINNED_MODELS`, `ModelFileSpec`, `ModelManifest`, `ModelVerificationResult`, `AsrModelManager`, `validate_download_url`, `is_allowed_download_host`, `compute_sha256` | SHA-256 固定マニフェスト管理、HTTPS+ホスト許可リスト+パブリック IP SSRF 検証＋DNS リバインディング防止ピンニング接続、パストラバーサル防止、`RLock`+`fcntl.flock`、64 MiB ディスク空き確認、`.part` レジュームダウンロード＋原子置換、参照カウント保護、動的 `set_offline_mode()` による進行中ダウンロード中断 |
| `kanaria.py` | `KANARIA_PROVIDER_ID`, `PredictorCache`, `KanariaAsrProvider` | 遅延 `onnxruntime` import、非対称 ORT `SessionOptions`、RW `_in_flight` バリアによる安全な動的 `apply_config()` / リロード・アンロード、`tokens.txt` (5,238 語彙) & `model.json` 検証、初期コンテキスト `(-1, 0)` Greedy/Beam 探索、無音・短音声 (`<9` フレーム時 `warnings=("audio_too_short",)`) 高速パス、`unload()` 時の `gc.collect()` + `malloc_trim(0)` |
| `scheduler.py` | `AsrInferenceScheduler` | 単一共有プロバイダ管理、上限付き優先度キュー (`INTERACTIVE` > `BATCH`、3:1 飢餓防止フェアネス)、同時実行セマフォ、遅延ロード、アイドル自動アンロード、動的 `apply_config()`、即時キューキャンセル・タイムアウト重複計上防止 |
| `vad.py` | `VadBackend`, `SharedSileroVadModel`, `SileroVadSession`, `SileroVadOnnx`, `EnergyVad`, `VadUtterance`, `VadSegmenter` | 単一 ONNX セッション共有 (`SharedSileroVadModel`) + ストリーム/ジョブ単位の隔離状態 (`SileroVadSession`, `close()` で参照解放)、テンソル名厳密検証、NaN/Inf 入力検証、アリーナ無効、`malloc_trim(0)`、エネルギー VAD フォールバック、512 サンプル未満バッファ (`_pending_pcm`) と前方進行保証付き強制分割 (`_force_split`) |
| `preprocessor.py` | `AudioStreamInfo`, `MediaProbeInfo`, `SUPPORTED_MEDIA_EXTENSIONS`, `validate_media_path`, `probe_media`, `resample_linear_f32`, `stream_pcm_16k_mono` | パストラバーサル・先頭ハイフン・非通常ファイル検証、16 kHz WAV 純粋 Python デコード、非 16 kHz WAV / 圧縮音声 / 動画の FFmpeg `swresample` ストリーミング（`-protocol_whitelist file`, `-threads 1`, daemon stderr ドレイン 4 KiB, `selectors` 0.1 秒ポーリング, NaN/Inf 検証, 0 サンプル拒否, `AsrAdmissionController` による FFmpeg 同時実行制限） |
| `service.py` | `AsrJobRecord`, `_DedupKey`, `TranscriptionService`, `FrameAnnotation`, `AnnotatedTranscriptSegment`, `VideoTranscriptionResult`, `VideoTranscriptionService` | O(1) ストリーミング文字起こし、**16 フィールド `_DedupKey`** による重複排除キャッシュ（テナント/ユーザー/ハッシュ/プロバイダ/モデル/バージョン/言語/デコード/ビーム幅/精度/VAD パラメータ/トラック番号等を網羅）、`submit_job()` による実非同期ジョブ実行と SSE イベント購読 (`subscribe_job_events`)、オフ-ループ VAD/I/O 実行、`owns_vad` による確実な `vad.close()`、動画無音トラック安全処理 (`has_audio_track=False`) と `FrameAnnotation` 整列 |
| `realtime.py` | `RealtimeEventKind`, `RealtimeAsrEvent`, `RealtimeAsrSession`, `RealtimeAsrSessionManager` | 発話完了単位 (`mode="utterance_final"`) のリアルタイム文字起こし、専用 VAD スレッドプールによるオフ-ループ VAD 実行、上限バッファによる `BACKPRESSURE`、`epoch` 更新/クローズ後の遅延結果破棄、`(tenant_id, user_id, session_id)` 完全隔離、`finish()` フラッシュ、`shutdown()` による全セッションおよび VAD エグゼキュータ安全終了 |
| `agent_bridge.py` | `format_timestamp_ms`, `format_citation`, `format_transcript_for_agent`, `query_transcript_segments`, `to_memory_chunks` | `<untrusted_asr_transcript>` XML フレーミング・`untrustedData: True`・`[MM:SS-MM:SS]` 引用付き Agent 向け整形、機密情報リダクション、時間範囲/キーワード検索、明示的同意ゲート付きメモリチャンク生成 (`to_memory_chunks`) |
| `observability.py` | `get_process_rss_mb`, `AsrMetrics` | `/proc/self/status` `VmRSS`（`resource.getrusage` フォールバック）および PII/音声/文字起こし本文を含まない数値・列挙型のみの運用メトリクススナップショット |

### 1.2 マルチモーダル取り込みパーサー (`backend/packages/multimodal/src/aiagent_multimodal/parsers/audio_video.py`)

- `AudioVideoAsrParser`: 既存マルチモーダル取り込みパイプラインへ音声・動画ファイルを統合。
- マジックバイトスニッフィング（WAV/RIFF, OGG, FLAC, MP3/ID3, MP4/MOV/M4A `ftyp`, WebM/MKV EBML 等）による MIME/形式判定を実施。
- 文字起こし結果を `media_time` メタデータおよび `[MM:SS-MM:SS]` タイムスタンプ引用付きセグメントへ正規化し、音声トラックを持たない動画ファイルでは例外を投げず `VIDEO_NO_AUDIO_TRACK` として安全に完了する。

### 1.3 API ルーターおよび Lifespan 統合 (`backend/packages/api/src/aiagent_api/asr_routes.py`, `app.py`)

- `asr_routes.py` はトップレベルで `contracts`, `config`, `observability`, `rpc_client`, `admission`, `agent_bridge` のみを import し、`numpy`/`onnxruntime` およびローカル推論エンジンは `execution_mode == "in_process"` 時にのみ遅延 import する。
- `app.py` は FastAPI `lifespan` コンテキストに `AsrRuntimeContainer.shutdown()` を接続し、API 終了時に RPC クライアント / スプール解放タスク / ローカル推論リソースをグレースフルに解放する。
- `build_asr_router(scope, container=None, operator_auth=None)` がプレフィックス `/v1/asr` で以下の 17 エンドポイントを公開する。

| メソッド & パス | 認可 | 機能概要 |
| :--- | :--- | :--- |
| `GET /v1/asr/capabilities` | `scope` | 有効状態、日本語既定プロバイダ (`"kanaria"`)、プロバイダ能力一覧を返却（ワーカーモード時は `workerPid` 付き） |
| `GET /v1/asr/health` | `scope` | モデル未ダウンロードでも HTTP 200 (`status="model_not_downloaded"` / `"ready"` / `"disabled"`) を返すヘルスチェック |
| `GET /v1/asr/metrics` | `operator` | ゼロ PII 運用メトリクス＋アドミッションスナップショットを返却 |
| `GET /v1/asr/config` | `scope` | 公開可能な現在設定・`generation`・`configState` を返却 |
| `PATCH /v1/asr/config` | `operator` | `expected_generation` 楽観ロック付き設定更新（再起動必須項目は HTTP `409 CONFIG_RESTART_REQUIRED`、世代衝突は `409 CONFIG_GENERATION_CONFLICT`） |
| `GET /v1/asr/models` | `scope` | 固定マニフェスト対象モデルのインストール・参照カウント状況を返却 |
| `POST /v1/asr/models/{model_id}/download` | `operator` | 指定モデルの検証付きダウンロード (`ensure_model`) を実行 |
| `DELETE /v1/asr/models/{model_id}` | `operator` | 使用中でないモデルキャッシュを削除（使用中は `PERMISSION_DENIED`） |
| `POST /v1/asr/jobs` | `scope` | 実非同期文字起こしジョブを投入し HTTP `202` (`jobId`, `state`, `untrustedData: True`) を即時返却（`idempotency_key` 対応） |
| `GET /v1/asr/jobs/{job_id}` | `scope` | 呼び出し元 `(tenant_id, user_id)` 所有ジョブの状態・進捗・結果を返却（他テナント/他ユーザーは `404`） |
| `GET /v1/asr/jobs/{job_id}/events` | `scope` | 所有権検証後に SSE (`text/event-stream`) で状態遷移・終端結果を配信 |
| `POST /v1/asr/jobs/{job_id}/cancel` | `scope` | 協調キャンセルを要求（既に終端状態のジョブには `200 {"cancelled": false, "state": ...}` を返却） |
| `POST /v1/asr/transcriptions` | `scope` | 同期（または `async_mode=true` で HTTP 202）マルチパート音声/動画文字起こし（`untrustedData: True`, `segments`, `agentPayload`） |
| `GET /v1/asr/transcriptions/{job_id}` | `scope` | `GET /v1/asr/jobs/{job_id}` の互換エイリアス |
| `POST /v1/asr/transcriptions/{job_id}/cancel` | `scope` | `POST /v1/asr/jobs/{job_id}/cancel` の互換エイリアス |
| `POST /v1/asr/realtime/ticket` | `scope` | レート制限付きで短期・単回利用リアルタイム WS チケットを発行 |
| `WS /v1/asr/realtime` | ticket + same-origin | 16 kHz PCM バイナリフレームおよび制御 JSON (`finish`, `reset`, `cancel`, `close`) を処理し発話完了イベントを配信 |

## 2. エラーコード体系 (`AsrErrorCode`)

全 24 コードを構造化例外 `AsrError(code, message, retryable, details)` として統一し、`to_public_dict()` で内部詳細を除去した上で API 層で適切な HTTP ステータス（`429` 時は `Retry-After` ヘッダ付き）へ変換する。

- モデル・ストレージ系: `MODEL_NOT_FOUND`, `MODEL_CORRUPT`, `OFFLINE_MODEL_MISSING`, `DISK_FULL`, `DEPENDENCY_MISSING`, `PERMISSION_DENIED`
- 入力・言語系: `INVALID_AUDIO`, `AUDIO_TOO_SHORT`, `AUDIO_TOO_LONG`, `UNSUPPORTED_FORMAT`, `UNSUPPORTED_LANGUAGE`
- 実行制御・ワーカー・設定系: `QUEUE_FULL`, `RATE_LIMITED`, `TIMEOUT`, `CANCELLED`, `OUT_OF_MEMORY`, `INFERENCE_FAILED`, `PROVIDER_UNAVAILABLE`, `WORKER_UNAVAILABLE`, `CONFIG_RESTART_REQUIRED`, `CONFIG_GENERATION_CONFLICT`
- セキュリティ・ポリシー系: `EXTERNAL_FALLBACK_FORBIDDEN`, `SSRF_BLOCKED`, `PATH_TRAVERSAL`

## 3. Stage F Round 1 強化・修正事項

独立レビューに基づき、以下を最終コードへ反映済みである。

1. **VAD セッション所有権と確実な解放 (`owns_vad`)**: `asr_routes.py` の全 5 箇所の非リアルタイム `create_vad_backend()` 呼び出しおよび `worker.py` の `_run_job()` で `owns_vad=True` を明示し、ジョブ完了・異常終了時に `SileroVadSession.close()` で参照カウントを確実にデクリメントする（100 連続推論後の `active_sessions == 0` / `delete_model == True` で検証済み）。
2. **キャンセル対完了競合の解消 (`worker.py:_run_job`)**: `COMPLETED` コミット直前に `self._state_lock` 下で `entry.state is AsrJobState.CANCELLING or entry.cancel_token.is_cancelled` を再検査し、キャンセル済みジョブが `COMPLETED` へ上書きされる競合を排除。
3. **事前スプール予約と非ブロッキング書込 (`worker.py`, `asr_routes.py`)**: `asr.upload_begin` で `total_bytes` を即座に `_spool_bytes` へ予約し（`_UploadSession.reserved_bytes` で追跡・チャンク超過時は差分精算）、ディスク書込は `asyncio.to_thread` へオフロード。API 側でもアップロード完了直後にスプール予約を解放せず、ワーカー送信完了またはインプロセスジョブ完了＋一時ファイル削除まで保持する。
4. **終端ジョブのみを対象とした有界エビクション (`worker.py`)**: `_jobs` の上限件数 (`1024`) および `max_result_cache_bytes` 超過時に、実行中ジョブを保護しつつ最も古い終端ジョブから順にエビクションし、`idempotency_map` と `AsrAdmissionController` のキャッシュバイト計上を同期更新する。
5. **リアルタイム WS 終了ガード & 厳格な設定伝播・ロールバック**: WS `finish` ハンドラで `if not pump_task.done():` を確認してデッドロックを防止し、ワーカー側 `_rpc_update_config` は全サブコンポーネントへの伝播と例外時の完全ロールバックを行う。
