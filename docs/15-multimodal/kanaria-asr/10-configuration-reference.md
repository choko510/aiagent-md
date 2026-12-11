# Kanaria Native ASR 設定リファレンス

- **対象 PR**: `#175`
- **Base SHA (`origin/main` PR `#172` マージ後)**: `6543ca616085341728547f4cae7e5ae559479335`
- **Final Code HEAD**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **更新日**: `2026-12-11`
- **参照ソース**: `backend/packages/multimodal/src/aiagent_multimodal/asr/config.py`, `worker.py`, `backend/packages/api/src/aiagent_api/asr_routes.py`, `deploy/compose/compose.asr.yaml`

## 1. 環境変数リファレンス

### 1.1 コア推論・モデル・VAD・アドミッション・実行モード設定（`AsrConfig.from_env()`）

真偽値パラメータは `1`/`true`/`yes`/`on`（真）または `0`/`false`/`no`/`off`（偽）を受け付け、それ以外は `ValueError` を送出します。

| 環境変数名 | エイリアス | 型 | 既定値 | 有効範囲 / 許容値 | 説明 |
| --- | --- | --- | --- | --- | --- |
| `AIAGENT_ASR_EXECUTION_MODE` | — | string | `in_process`（Compose では `worker`） | `worker`, `in_process` | 実行モード。`worker` 時は全操作を認証付き RPC 経由でワーカーへ委譲（インプロセスへの暗黙フォールバック禁止） |
| `AIAGENT_ASR_WORKER_ENDPOINT` | — | string | 空（Compose では `tcp:asr-worker:9110`） | `tcp:<host>:<port>` / `unix:<path>` | API から **isolated ASR worker service** への接続先エンドポイント |
| `AIAGENT_ASR_WORKER_RPC_BIND` | — | string | `tcp:0.0.0.0:9110` | `tcp:<host>:<port>` / `unix:<path>` | ワーカー側 `RpcServer` のバインド先 |
| `AIAGENT_ASR_WORKER_HEALTH_HOST` | `AIAGENT_ASR_HOST` | string | `127.0.0.1` | IP / ホスト名 | ワーカー側ローカル HTTP ヘルスプローブのバインドアドレス |
| `AIAGENT_ASR_WORKER_HEALTH_PORT` | `AIAGENT_ASR_PORT` | int | `9111` | `1..65535` | ワーカー側ローカル HTTP ヘルスプローブの待受ポート |
| `AIAGENT_ASR_CONFIG_STATE_PATH` | — | Path | `None`（Compose では `/var/lib/aiagent/asr-models/runtime-config.json`） | 書き込み可能な JSON パス | ランタイム設定オーバーライドの永続化先。起動時に `load_runtime_overrides()` で自動復元（ハイドレーション） |
| `AIAGENT_ASR_PRESET` | — | string | `low_resource` | `low_resource`, `balanced`, `quality` | リソースプリセット。まずプリセットを適用し、個別環境変数で上書き |
| `AIAGENT_ASR_MODEL_ID` | — | string | `kanaria-v1.0-int8` | 非空文字列（マニフェスト登録 ID） | 使用する ASR モデル ID。未指定かつ `PRECISION=fp32` の場合は `kanaria-v1.0-fp32` を自動選択 |
| `AIAGENT_ASR_PRECISION` | — | string | `int8` | `int8`, `fp32` | 推論精度 |
| `AIAGENT_ASR_MODEL_CACHE_DIR` | `AIAGENT_ASR_MODEL_DIR` | Path | `${XDG_CACHE_HOME:-~/.cache}/aiagent_multimodal/asr`（Docker では `/var/lib/aiagent/asr-models`） | 書き込み可能なディレクトリパス | モデルキャッシュ格納先。両方指定時は `AIAGENT_ASR_MODEL_CACHE_DIR` を優先 |
| `AIAGENT_ASR_SPOOL_DIR` | — | Path | システム一時領域（Docker では `/var/lib/aiagent/asr-spool`） | 書き込み可能なディレクトリパス | チャンクアップロード一時スプール格納先 |
| `AIAGENT_ASR_ENCODER_THREADS` | — | int | `1`（プリセット依存） | `>= 1`（`effective_cpu_count() // max_concurrency` 以下に自動クランプ） | ONNX エンコーダ `intra_op_num_threads` |
| `AIAGENT_ASR_DECODER_THREADS` | — | int | `1` | `>= 1` | ONNX デコーダ `intra_op_num_threads` |
| `AIAGENT_ASR_JOINER_THREADS` | — | int | `1` | `>= 1` | ONNX ジョイナー `intra_op_num_threads` |
| `AIAGENT_ASR_INTER_OP_THREADS` | — | int | `1` | `>= 1` | ONNX `inter_op_num_threads` |
| `AIAGENT_ASR_ENABLE_ENCODER_MEM_ARENA` | — | bool | `false`（`quality` で `true`） | bool | エンコーダ ONNX セッションの CPU メモリアリーナ有効化 |
| `AIAGENT_ASR_ENABLE_ENCODER_MEM_PATTERN` | — | bool | `false`（`quality` で `true`） | bool | エンコーダ ONNX セッションのメモリパターン最適化有効化 |
| `AIAGENT_ASR_MAX_CONCURRENCY` | — | int | `1` | `>= 1` | 同時推論ワーカー上限 |
| `AIAGENT_ASR_MAX_QUEUE_SIZE` | — | int | `8` | `>= 1` | スケジューラの待機キュー上限 |
| `AIAGENT_ASR_IDLE_UNLOAD_SECONDS` | — | float | `120.0`（プリセット依存） | `>= 0.0`（`0.0` で自動アンロード無効） | アイドル後にモデルをアンロードするまでの秒数 |
| `AIAGENT_ASR_DECODING_MODE` | — | string | `greedy`（`quality` で `beam_search`） | `greedy`, `beam_search` | Transducer デコード方式 |
| `AIAGENT_ASR_BEAM_WIDTH` | — | int | `4` | `>= 1` | `beam_search` 時のビーム幅 |
| `AIAGENT_ASR_AUTO_UPDATE` | — | bool | `false` | bool | モデル自動更新フラグ（既定無効） |
| `AIAGENT_ASR_OFFLINE_MODE` | — | bool | `false`（Compose では `1`） | bool | `true` の場合、モデル取得のための外部通信を全面禁止（動的切替時は進行中ダウンロードを即座に中断・ロールバック） |
| `AIAGENT_ASR_ALLOW_EXTERNAL_FALLBACK` | — | bool | `false` | bool | `false`（既定）の場合、ローカル ASR 失敗時に外部クラウド API へフォールバックしない |
| `AIAGENT_ASR_VAD_THRESHOLD` | — | float | `0.5` | `0.0 <= v <= 1.0` | Silero VAD 発話判定しきい値 |
| `AIAGENT_ASR_VAD_MIN_SPEECH_MS` | — | int | `250` | `>= 0` | 有効発話とみなす最小継続時間（ミリ秒） |
| `AIAGENT_ASR_VAD_MIN_SILENCE_MS` | — | int | `400` | `>= 0` | 発話区切りとみなす最小無音時間（ミリ秒） |
| `AIAGENT_ASR_VAD_SPEECH_PAD_MS` | — | int | `150` | `>= 0` | 発話前後に付与するパディング時間（ミリ秒） |
| `AIAGENT_ASR_VAD_MAX_UTTERANCE_MS` | — | int | `25000` | `>= 1000`（`VadSegmenter` で最大 `55000` ms） | 単一セグメントの最大長（ミリ秒） |
| `AIAGENT_ASR_MAX_INPUT_BYTES` | — | int | `67108864`（64 MiB） | `> 0` | 単一アップロード・入力ファイルサイズ上限（Compose で `api` と `asr-worker` の双方へ同一値を転送） |
| `AIAGENT_ASR_MAX_SPOOL_BYTES` | — | int | `100663296`（96 MiB） | `> 0` | 同時アップロード用スプール総バイト上限（Compose で `api` / `asr-worker` へ同一値を転送、tmpfs `128m` 以内） |
| `AIAGENT_ASR_MAX_AUDIO_DURATION_SECONDS` | — | float | `14400.0`（4 時間） | `> 0.0` | 入力音声の最大長上限（秒） |
| `AIAGENT_ASR_TIMEOUT_SECONDS` | — | float | `600.0` | `> 0.0` | 推論ジョブおよび RPC タイムアウト（秒、Compose で `api` / `asr-worker` へ同一値を転送） |

### 1.2 認証・シークレット関連の環境変数（`*_FILE` Docker Secrets 対応）

| 環境変数名 | `_FILE` 変種 | 説明 |
| --- | --- | --- |
| `AIAGENT_ASR_ENABLED` | — | Native ASR サブシステム全体の有効 / 無効切替（既定 `true`） |
| `AIAGENT_API_ASR_RPC_KEY` | `AIAGENT_API_ASR_RPC_KEY_FILE` | API → Worker 間の HMAC-SHA256 RPC 共有鍵（32 バイト以上の hex、`aiagent_core.config.secret` 経由） |
| `AIAGENT_ASR_WORKER_RPC_KEYS` | `AIAGENT_ASR_WORKER_RPC_KEYS_FILE` | ワーカー側が受理する caller 別 RPC 鍵マップ（例: `api:<hex64>`） |
| `AIAGENT_ASR_OPERATOR_TOKEN` | `AIAGENT_ASR_OPERATOR_TOKEN_FILE` | 管理系エンドポイント用 `X-ASR-Operator-Token` の共有シークレット（`aiagent_core.config.secret` 経由＋定数時間比較） |

### 1.3 Docker Compose リソース・ボリューム制御変数（`compose.asr.yaml`）

`AIAGENT_IMAGE_PREFIX` (`aiagent`), `TAG` (`dev`), `AIAGENT_SECRETS_DIR` (`./secrets`), `AIAGENT_ASR_CPU_LIMIT` (`1.0`), `AIAGENT_ASR_MEM_LIMIT` (`768m`), `AIAGENT_ASR_PIDS_LIMIT` (`128`), `AIAGENT_ASR_SPOOL_TMPFS_SIZE` (`128m`), `AIAGENT_ASR_MODEL_VOLUME` (`aiagent-asr-model-cache`), `MALLOC_ARENA_MAX` (`2`), `OMP_NUM_THREADS` (`1`), `OPENBLAS_NUM_THREADS` (`1`)。

## 2. cgroup v1/v2 CPU クォータ検出とリソースプリセット（`AsrResourcePreset`）

`detect_cgroup_cpu_limit()` および `effective_cpu_count()` は `os.sched_getaffinity(0)`、Linux cgroup v2（`/sys/fs/cgroup/cpu.max`）、cgroup v1（`cpu.cfs_quota_us` / `cpu.cfs_period_us`）の最小値から実効 CPU コア数 `cpu` を算出し、`encoder_threads <= max(1, cpu // max_concurrency)` を自動クランプします。

| 設定項目 | `low_resource`（既定） | `balanced` | `quality` |
| --- | --- | --- | --- |
| `encoder_threads` | `1` | `min(2, cpu)` | `cpu` |
| `decoder_threads` / `joiner_threads` / `inter_op_threads` | `1` / `1` / `1` | `1` / `1` / `1` | `1` / `1` / `1` |
| `enable_encoder_mem_arena` / `enable_encoder_mem_pattern` | `False` / `False` | `False` / `False` | `True` / `True` |
| `max_concurrency` / `max_queue_size` | `1` / `8` | `1` / `8` | `1` / `8` |
| `idle_unload_seconds` | `120.0` | `300.0` | `0.0` |
| `decoding_mode` / `beam_width` | `greedy` / `4` | `greedy` / `4` | `beam_search` / `4` |

## 3. 単一世代管理 (`config_generation`) とランタイム設定分類

`PATCH /v1/asr/config`（オペレータ権限必須）は、単一ソースの `config_generation` と状態機械 (`ACTIVE` / `APPLYING`) により排他制御されます。
- リクエストに `expected_generation` を指定した場合、現在世代と不一致なら HTTP **`409 CONFIG_GENERATION_CONFLICT`** を返します。
- 起動時に `config_state_path` が存在する場合、`AsrWorkerRuntime` / `AsrRuntimeContainer` の双方が `load_runtime_overrides()` で既存オーバーライドを復元し、再起動後の初回 `PATCH` でも過去の上書きを消失させません。
- `offline_mode=true` への動的変更時は `AsrModelManager.set_offline_mode(True)` を伝播し、進行中のモデルダウンロードを中断・クリーンアップします。検証や適用に失敗した場合は全サブコンポーネント（`admission`, `model_manager`, `kanaria`, `scheduler`, `transcription_service`, `realtime_manager`）を直前の `old_config` / `old_enabled` へロールバックします。

### 3.1 動的即時反映フィールド (`DYNAMIC_CONFIG_FIELDS` + `enabled`)
モデル再ロード不要で即時反映・永続化可能:
- `enabled`, `decoding_mode`, `beam_width`, `idle_unload_seconds`, `offline_mode`, `allow_external_fallback`, `auto_update`
- `vad_threshold`, `vad_min_speech_ms`, `vad_min_silence_ms`, `vad_speech_pad_ms`, `vad_max_utterance_ms`
- `max_input_bytes`, `max_spool_bytes`, `max_audio_duration_seconds`, `timeout_seconds`, `max_queue_size`, `job_result_ttl_seconds`, `max_result_cache_bytes`
- `max_concurrent_uploads`, `max_ffmpeg_processes`, `max_vad_concurrency`, `max_tenant_concurrent_jobs`, `max_user_concurrent_jobs`, `max_tenant_realtime_sessions`, `max_user_realtime_sessions`, `max_realtime_session_seconds`, `realtime_idle_timeout_seconds`, `max_tickets_per_user_per_minute`, `max_ticket_store_size`

### 3.2 リロード伴随フィールド (`RELOAD_CONFIG_FIELDS`)
`KanariaAsrProvider.apply_config()` の RW `_in_flight` バリアを通じて安全にセッションを再構築して反映:
- `preset`, `model_id`, `precision`, `encoder_threads`, `decoder_threads`, `joiner_threads`, `inter_op_threads`, `enable_encoder_mem_arena`, `enable_encoder_mem_pattern`, `max_concurrency`

### 3.3 再起動必須フィールド (`RESTART_REQUIRED_FIELDS` → HTTP `409 Conflict`)
ランタイム変更を拒否し HTTP **`409 CONFIG_RESTART_REQUIRED`** を返却（プロセス再起動＋環境変数変更で適用）:
- `execution_mode`, `worker_endpoint`, `worker_rpc_bind`, `worker_health_host`, `worker_health_port`, `model_cache_dir`, `spool_dir`, `config_state_path`
