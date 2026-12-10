# Kanaria Native ASR 設定リファレンス

- **対象 PR**: `#175`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **作成日**: `2026-12-11`
- **参照ソース**: `backend/packages/multimodal/src/aiagent_multimodal/asr/config.py`, `worker.py`, `backend/packages/api/src/aiagent_api/asr_routes.py`, `deploy/compose/compose.asr.yaml`

## 1. 環境変数リファレンス

### 1.1 コア推論・モデル・VAD・制限設定（`AsrConfig.from_env()`）

真偽値パラメータは `1`/`true`/`yes`/`on`（真）または `0`/`false`/`no`/`off`（偽）を受け付け、それ以外は `ValueError` を送出します。

| 環境変数名 | エイリアス | 型 | 既定値 | 有効範囲 / 許容値 | 説明 |
| --- | --- | --- | --- | --- | --- |
| `AIAGENT_ASR_PRESET` | — | string | `low_resource` | `low_resource`, `balanced`, `quality` | リソースプリセット。まずプリセットを適用し、個別環境変数で上書き |
| `AIAGENT_ASR_MODEL_ID` | — | string | `kanaria-v1.0-int8` | 非空文字列（マニフェスト登録 ID） | 使用する ASR モデル ID。未指定かつ `PRECISION=fp32` の場合は `kanaria-v1.0-fp32` を自動選択 |
| `AIAGENT_ASR_PRECISION` | — | string | `int8` | `int8`, `fp32` | 推論精度 |
| `AIAGENT_ASR_MODEL_CACHE_DIR` | `AIAGENT_ASR_MODEL_DIR` | Path | `${XDG_CACHE_HOME:-~/.cache}/aiagent_multimodal/asr`（Docker では `/var/lib/aiagent/asr-models`） | 書き込み可能なディレクトリパス | モデルキャッシュ格納先。両方指定時は `AIAGENT_ASR_MODEL_CACHE_DIR` を優先 |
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
| `AIAGENT_ASR_OFFLINE_MODE` | — | bool | `false` | bool | `true` の場合、モデル取得のための外部通信を全面禁止 |
| `AIAGENT_ASR_ALLOW_EXTERNAL_FALLBACK` | — | bool | `false` | bool | `false`（既定）の場合、ローカル ASR 失敗時に外部クラウド API へフォールバックしない |
| `AIAGENT_ASR_VAD_THRESHOLD` | — | float | `0.5` | `0.0 <= v <= 1.0` | Silero VAD 発話判定しきい値 |
| `AIAGENT_ASR_VAD_MIN_SPEECH_MS` | — | int | `250` | `>= 0` | 有効発話とみなす最小継続時間（ミリ秒） |
| `AIAGENT_ASR_VAD_MIN_SILENCE_MS` | — | int | `400` | `>= 0` | 発話区切りとみなす最小無音時間（ミリ秒） |
| `AIAGENT_ASR_VAD_SPEECH_PAD_MS` | — | int | `150` | `>= 0` | 発話前後に付与するパディング時間（ミリ秒） |
| `AIAGENT_ASR_VAD_MAX_UTTERANCE_MS` | — | int | `25000` | `>= 1000`（`VadSegmenter` 側で最大 `55000` ms に制限） | 単一セグメントの最大長（ミリ秒） |
| `AIAGENT_ASR_MAX_INPUT_BYTES` | — | int | `524288000`（500 MiB） | `> 0` | アップロード・入力ファイルサイズ上限（バイト） |
| `AIAGENT_ASR_MAX_AUDIO_DURATION_SECONDS` | — | float | `14400.0`（4 時間） | `> 0.0` | 入力音声の最大長上限（秒） |
| `AIAGENT_ASR_TIMEOUT_SECONDS` | — | float | `600.0` | `> 0.0` | 推論ジョブのタイムアウト（秒） |

### 1.2 ワーカー・API・認可関連の環境変数（`worker.py` / `asr_routes.py`）

| 環境変数名 | エイリアス | 型 | 既定値 | 説明 |
| --- | --- | --- | --- | --- |
| `AIAGENT_ASR_ENABLED` | — | bool | `true` | Native ASR サブシステム全体の有効 / 無効切替。`false` 時は API `/transcriptions`・`/realtime/ticket` が `503`、`/readyz` が `disabled` を返す |
| `AIAGENT_ASR_WORKER_HOST` | `AIAGENT_ASR_HOST` | string | `127.0.0.1`（Docker では `0.0.0.0`） | スタンドアロンワーカー HTTP サーバのバインドアドレス |
| `AIAGENT_ASR_WORKER_PORT` | `AIAGENT_ASR_PORT` | int | `9110` | スタンドアロンワーカー HTTP サーバの待受ポート |
| `AIAGENT_ASR_OPERATOR_TOKEN` | — | string | 空（未設定） | API のオペレータ専用エンドポイントに対して `X-ASR-Operator-Token` ヘッダを定数時間比較（`hmac.compare_digest`）で認可するための共有シークレット |

### 1.3 Docker Compose リソース・ボリューム制御変数（`compose.asr.yaml`）

| 環境変数名 | 既定値 | 説明 |
| --- | --- | --- |
| `AIAGENT_IMAGE_PREFIX` | `aiagent` | イメージプレフィックス |
| `TAG` | `dev` | イメージタグ |
| `AIAGENT_ASR_CPU_LIMIT` | `1.0` | コンテナ CPU 上限（`deploy.resources.limits.cpus`） |
| `AIAGENT_ASR_MEM_LIMIT` | `768m` | コンテナメモリ上限（`deploy.resources.limits.memory`） |
| `AIAGENT_ASR_PIDS_LIMIT` | `128` | コンテナプロセス数上限（`deploy.resources.limits.pids`） |
| `AIAGENT_ASR_MODEL_VOLUME` | `aiagent-asr-model-cache` | モデルキャッシュ用 Docker ボリューム名 |
| `MALLOC_ARENA_MAX` | `2` | glibc malloc アリーナ数の上限 |
| `OMP_NUM_THREADS` | `1` | OpenMP スレッド数上限 |
| `OPENBLAS_NUM_THREADS` | `1` | OpenBLAS スレッド数上限 |

## 2. リソースプリセット詳細（`AsrResourcePreset`）

`effective_cpu_count()` は `os.sched_getaffinity(0)` と Linux cgroup v2（`/sys/fs/cgroup/cpu.max`）および cgroup v1（`cpu.cfs_quota_us` / `cpu.cfs_period_us`）の最小値から実効 CPU コア数 `cpu` を算出し、`encoder_threads <= max(1, cpu // max_concurrency)` を保証します。

| 設定項目 | `low_resource`（既定） | `balanced` | `quality` |
| --- | --- | --- | --- |
| `encoder_threads` | `1` | `min(2, cpu)` | `cpu` |
| `decoder_threads` | `1` | `1` | `1` |
| `joiner_threads` | `1` | `1` | `1` |
| `inter_op_threads` | `1` | `1` | `1` |
| `enable_encoder_mem_arena` | `False` | `False` | `True` |
| `enable_encoder_mem_pattern` | `False` | `False` | `True` |
| `max_concurrency` | `1` | `1` | `1` |
| `max_queue_size` | `8` | `8` | `8` |
| `idle_unload_seconds` | `120.0` | `300.0` | `0.0` |
| `decoding_mode` | `greedy` | `greedy` | `beam_search` |
| `beam_width` | `4` | `4` | `4` |

## 3. ランタイム変更（`PATCH /v1/asr/config`）の可変・不変フィールド

`PATCH /v1/asr/config` は **オペレータ権限必須（非オペレータは `403 OPERATOR_REQUIRED`）** であり、`copy.deepcopy(self._config)` 上で全フィールドを更新後に `candidate.validate()` を実行します。1 つでも不正値が含まれる場合は **アトミックにロールバック** され、HTTP `400 INVALID_CONFIG` を返します。

### ランタイム変更可能（Mutable）フィールド

| フィールド | 挙動・伝播先 |
| --- | --- |
| `preset` | `candidate.apply_preset(...)` を適用（同一パッチ内の他フィールドでさらに上書き可能） |
| `decoding_mode` | `greedy` / `beam_search` を即時切替 |
| `beam_width` | `>= 1` の整数へ更新 |
| `idle_unload_seconds` | `>= 0.0` の浮動小数点へ更新 |
| `offline_mode` | `bool` 更新 |
| `allow_external_fallback` | `bool` 更新 |
| `vad_threshold` | `0.0`〜`1.0` の範囲で更新 |
| `vad_min_speech_ms` | `>= 0` の整数へ更新 |
| `vad_min_silence_ms` | `>= 0` の整数へ更新 |
| `vad_speech_pad_ms` | `>= 0` の整数へ更新 |
| `vad_max_utterance_ms` | `>= 1000` の整数へ更新 |
| `enabled` | `AsrRuntimeContainer.enabled`、`TranscriptionService.enabled`、`RealtimeAsrSessionManager._enabled` へ同時伝播 |

### 起動時固定（Immutable / `PATCH` 対象外）フィールド

以下のフィールドはプロセス起動時の環境変数（`AsrConfig.from_env()`）でのみ設定され、`PATCH /v1/asr/config` のペイロードに含まれても無視されます（セキュリティ・スレッドプール整合性保護のため）:

- `model_id`, `precision`, `model_cache_dir`
- `encoder_threads`, `decoder_threads`, `joiner_threads`, `inter_op_threads`
- `enable_encoder_mem_arena`, `enable_encoder_mem_pattern`
- `max_concurrency`, `max_queue_size`
- `auto_update`, `max_input_bytes`, `max_audio_duration_seconds`, `timeout_seconds`
