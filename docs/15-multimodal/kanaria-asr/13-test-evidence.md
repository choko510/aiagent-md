# Kanaria Native ASR 自動テスト・検証証跡

- **対象 PR**: `#175`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **検証実施日**: `2026-12-11`

## 1. ローカル検証サマリー（Final Code HEAD `23182131`）

| 検証項目 | 実行コマンド | 結果 | 備考 |
| --- | --- | --- | --- |
| **Ruff Lint** | `uv run ruff check packages/multimodal/src/aiagent_multimodal/asr packages/api/src/aiagent_api/asr_routes.py tests/test_kanaria_asr.py` | **PASS（0 errors）** | line-length 120, target py312 |
| **Ruff Format** | `uv run ruff format --check packages/multimodal/src/aiagent_multimodal/asr packages/api/src/aiagent_api/asr_routes.py tests/test_kanaria_asr.py` | **PASS（0 diffs）** | 全 16 ファイル整形済み |
| **Mypy Strict** | `uv run mypy packages/multimodal/src/aiagent_multimodal/asr packages/api/src/aiagent_api/asr_routes.py` | **PASS（0 errors）** | `from __future__ import annotations` + strict typing |
| **Kanaria ASR 統合テスト（実モデル含む）** | `AIAGENT_ASR_REAL_MODEL_TESTS=1 AIAGENT_ASR_MODEL_CACHE_DIR=/tmp/kanaria-bench-cache uv run pytest tests/test_kanaria_asr.py -v` | **31 passed in 3.53s（0 failed, 0 warnings）** | オフライン/モック 29 件 + 実モデル 2 件 |
| **既存マルチモーダル回帰テスト** | `uv run pytest packages/multimodal/tests`（既存スイート） | **74 passed, 3 skipped, 0 failed** | 既存機能へのリグレッションなし |

## 2. `tests/test_kanaria_asr.py` テスト内訳（計 31 件）

### 2.1 コア契約・モデル管理・スケジューラ・ストリーミング（18 件）

1. **契約 & プロバイダレジストリ（5 件）**
   - 日本語デフォルトの Kanaria 解決、明示プロバイダ優先、非日本語への誤適用防止、外部フォールバック既定禁止、Kanaria 機能宣言の誠実性（未サポート項目を捏造しない）
2. **特徴量抽出 & モデル管理（3 件）**
   - Kaldi Fbank 1 秒入力形状・極短（len=1）処理・NaN 拒否、SSRF / ホスト許可リスト、パストラバーサル / オフラインモード / 破損ファイル検出 / 使用中モデル削除拒否
3. **設定 & スケジューラ（2 件）**
   - `low_resource` 既定値 & cgroup v1/v2 CPU 上限パース、共有プロバイダのキュー満杯・優先度公平性・キャンセル・アイドルアンロード
4. **VAD・前処理・文字起こし・動画統合（4 件）**
   - `VadSegmenter` の発話/無音検出と強制分割、`preprocessor` の WAV デコード・リサンプリング・パス防御、`TranscriptionService` の重複排除・進捗・キャンセル・テナント分離、`VideoTranscriptionService` の無音動画（`has_audio_track=False`）および音声付き MP4 処理
5. **リアルタイム・エージェント連携・ワーカー・FastAPI ルート（4 件）**
   - `RealtimeAsrSessionManager` の `utterance_final` / `BACKPRESSURE` / `epoch` 破棄 / セッション分離、`agent_bridge` の引用整形・検索・メモリチャンク化、`AsrWorkerRuntime` の `/healthz`・`/readyz`・`/metrics`（ゼロ PII）、FastAPI HTTP + チケット認証 WebSocket E2E

### 2.2 Wave 9 Round-2 セキュリティ & 信頼性回帰テスト（11 件）

`TestReviewCSecurityAndReliabilityRegressions` にて、Round 1 独立レビューで指摘された全セキュリティ・信頼性項目を自動回帰テスト化しています:

- `test_ws_rejects_unauthenticated_query_params_cross_origin_and_replay`: 未認証拒否（`1008`）、クエリパラメータ（`tenant_id`/`user_id`/`ticket`）拒否、クロスオリジン `Origin` 拒否、単回使用チケットのリプレイ拒否
- `test_ws_accepts_subprotocol_ticket_and_rejects_oversized_frame`: `Sec-WebSocket-Protocol: asr-ticket.<token>` 受理および 262,144 B 超過フレーム切断（`1009`）
- `test_operator_endpoints_fail_closed_403_and_accept_operator_token`: 非オペレータに対する `403`（`/metrics`, `PATCH /config`, `/models/*/download`, `DELETE /models/*`）、`X-ASR-Operator-Token` 定数時間検証、ロール認可
- `test_same_tenant_cross_user_dedup_isolation`: 同一テナント内 `u1` / `u2` 間での重複排除キャッシュ非共有
- `test_atomic_config_patch_rollback_and_realtime_disable_propagation`: 不正値混在時のアトミックロールバック（`400`）および `enabled=False` の `realtime_manager` 伝播
- `test_transcription_upload_validation_and_cross_tenant_cancel`: 空アップロード（`400`）、`max_input_bytes` 超過（`413`）、他テナントキャンセル拒否（`404`）
- `test_audio_bytes_extension_validation_and_duration_cap`: `audio_bytes` 拡張子トラバーサル/未許可拡張子拒否（`UNSUPPORTED_FORMAT`）および `max_audio_duration_seconds` 超過拒否（`AUDIO_TOO_LONG`）
- `test_agent_bridge_max_chars_enforced_on_segments_and_summary`: `segments`・`summaryText` 双方での `max_chars` 厳密適用
- `test_model_manager_rejects_non_443_port`: `443` 以外のポート拒否（`SSRF_BLOCKED`）
- `test_vad_segmenter_nan_rejection_non_512_buffering_and_small_max_utterance`: NaN 拒否（`INVALID_AUDIO`）、非 512 サンプルチャンクの無欠落バッファリング、短 `max_utterance_ms` でのスラッシング防止
- `test_scheduler_immediate_queued_cancel_and_timeout_not_double_counted`: 待機キュー内ジョブの即時キャンセル起床、およびタイムアウト時の `jobs_cancelled` 非二重計上

### 2.3 オプトイン実モデル検証テスト（2 件）

`AIAGENT_ASR_REAL_MODEL_TESTS=1` 指定時にのみ実行され、通常のオフライン CI から分離されています:
- `test_real_kanaria_int8_loads_and_transcribes`: 実 `kanaria-v1.0-int8` ONNX モデルのロード・推論・アンロード
- `test_real_silero_vad_v63_scores_audio`: 実 `silero-vad-v6.3` ONNX モデルのロード・スコア算出・アンロード

## 3. GitHub Actions CI ステータス（PR `#175`）

- PR `#175` 上の必須 GitHub Actions ワークフロー（Python Lint / Type Check / Unit Test / Docker Compose Validation / Cross-Contract Audit 等）は、プッシュ後に最新のライブ CI チェック結果を参照・確認した上でマージ判定を行います（詳細は `15-external-gates.md` の Gate 5 を参照）。
