# Kanaria Native ASR 自動テスト・検証証跡

- **対象 PR**: `#175`（Draft）
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **origin/main 統合コミット（PR `#172` `fbe044d5` マージ後）**: `6543ca616085341728547f4cae7e5ae559479335`
- **検証実施日**: `2026-12-11`

## 1. ローカル検証サマリー（Final Code HEAD `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`）

| 検証項目 | 実行コマンド | 結果 | 備考 |
| --- | --- | --- | --- |
| **Ruff Format** | `uv run ruff format --check`（ASR / マルチモーダル / API / テスト全対象） | **PASS（0 errors / 0 diffs）** | line-length 120, target py312 |
| **Ruff Lint** | `uv run ruff check`（ASR / マルチモーダル / API / テスト全対象） | **PASS（0 errors）** | 全対象ファイル警告ゼロ |
| **Mypy Strict** | `uv run mypy --strict`（全 18 ASR / マルチモーダル / API ソースファイル） | **PASS（0 errors）** | `from __future__ import annotations` + strict typing |
| **ASR + マルチモーダル全統合テスト（実モデル含む）** | `AIAGENT_ASR_REAL_MODEL_TESTS=1 uv run pytest tests/test_kanaria_asr.py tests/test_multimodal*.py -q` | **120 passed, 14 skipped, 0 failed in 8.38s** | `test_kanaria_asr.py` **46/46**（実 ONNX モデル 2/2、`TestStageFRegressions` 6/6 含む） |
| **Python-First 静的契約監査** | `python3 audit/cross-contract/check_python_first.py` | **PASS** | `PASS python-first static audit: triggered=77 ledger=78 A=39 B=35 C=9` |

## 2. `tests/test_kanaria_asr.py` テスト内訳（計 46 件 — 46/46 PASS）

### 2.1 コア契約・モデル管理・スケジューラ・ストリーミング（19 件）

1. **契約 & プロバイダレジストリ（5 件）**: 日本語既定 Kanaria 解決、明示プロバイダ優先、非日本語誤適用防止、外部フォールバック既定禁止、機能宣言の誠実性
2. **特徴量抽出 & モデル管理（3 件）**: Kaldi Fbank 1 秒形状・`len=1`・NaN 拒否、SSRF / ホスト許可リスト、パストラバーサル / オフラインモード / 破損検出 / 使用中モデル削除拒否
3. **設定 & スケジューラ（2 件）**: `low_resource` 既定値 & cgroup v1/v2 上限パース、共有プロバイダのキュー満杯・優先度公平性・キャンセル・アイドルアンロード
4. **VAD・前処理・文字起こし・動画統合（4 件）**: `VadSegmenter` 発話/無音検出・強制分割、`preprocessor` WAV デコード・リサンプリング・パス防御、`TranscriptionService` 重複排除・進捗・キャンセル・テナント分離、`VideoTranscriptionService` 無音動画および音声付き MP4
5. **リアルタイム・エージェント連携・ワーカー・FastAPI ルート（5 件）**: `RealtimeAsrSessionManager` の `utterance_final` / `BACKPRESSURE` / `epoch` 破棄、`agent_bridge` 引用整形・メモリチャンク化、`AsrWorkerRuntime` `/healthz`・`/readyz`・`/metrics`（ゼロ PII）、**RPC 鍵未設定時 Fail-Closed（`RuntimeError`）**、FastAPI HTTP + チケット認証 WebSocket E2E

### 2.2 Wave 9 セキュリティ & 信頼性回帰テスト（11 件）

`TestReviewCSecurityAndReliabilityRegressions`（11/11 PASS）:
- WebSocket 事前認証・クエリパラメータ拒否・クロスオリジン拒否・単回使用チケットリプレイ拒否・262,144 B フレーム上限（`1009`）
- オペレータエンドポイント Fail-Closed（`403`）・定数時間トークン検証
- 同一テナント内ユーザー間重複排除キャッシュ分離、アトミック設定ロールバック、アップロード検証・他テナントキャンセル拒否（`404`）、`audio_bytes` 拡張子検証・尺上限、`agent_bridge` `max_chars` 厳密適用、非 443 ポート拒否（`SSRF_BLOCKED`）、VAD NaN 拒否・非 512 バッファリング・小 `max_utterance_ms` スラッシング防止、スケジューラ即時キャンセル起床・タイムアウト二重計上防止

### 2.3 オプトイン実 ONNX モデル検証テスト（2 件 — 2/2 PASS）

`AIAGENT_ASR_REAL_MODEL_TESTS=1` 実行時に実 ONNX モデルを検証:
- `test_real_kanaria_int8_loads_and_transcribes`: 実 `kanaria-v1.0-int8` ONNX モデルのロード・推論・アンロード
- `test_real_silero_vad_v63_scores_audio`: 実 `silero-vad-v6.3` ONNX モデルのロード・スコア算出・アンロード

### 2.4 R11 ハードニング & 統合回帰テスト（8 件 — 8/8 PASS）

`TestR11HardeningAndIntegration`:
- `test_p1_01_worker_rpc_loopback_auth_fail_closed_and_recovery`: 実ループバック `AsrWorkerRuntime` + `RemoteAsrClient` + FastAPI `TestClient`（`execution_mode="worker"`）での HMAC-SHA256 認証 RPC、未認証拒否、ワーカー停止時 `503 WORKER_UNAVAILABLE`（無断インプロセスフォールバックなし）、復旧後再疎通
- `test_p1_02_multimodal_audio_video_parser_detection_and_agent_bridge`: 音声/動画 9 形式検出・`AudioVideoAsrParser`・`agent_bridge` 統合
- `test_p1_03_p2_04_config_propagation_restart_required_rollback_and_persistence`: 設定伝播・`CONFIG_RESTART_REQUIRED`・ロールバック・永続化
- `test_p1_04_p1_05_vad_100_runs_session_isolation_zero_refcount_leak_and_off_loop`: 100 回連続 VAD 実行でのセッション分離・参照カウント漏れゼロ・イベントループ非ブロッキング検証
- `test_p1_06_admission_limits_ticket_rate_limit_and_job_registry_eviction`: Admission 上限・チケット `429 Retry-After`・ジョブレジストリ実行中ジョブ保護
- `test_p1_07_async_jobs_202_progress_cancel_and_cross_tenant_isolation`: `202 Accepted` 非同期ジョブ・進捗・途中キャンセル・他テナント `404` 分離
- `test_p2_01_p2_02_p2_05_lazy_imports_idempotent_shutdown_and_operator_fail_closed`: 遅延インポート（`numpy`/`onnxruntime` 未読込）・冪等シャットダウン・`_operator_scope` Fail-Closed
- `test_7f_dedup_key_decoding_vad_params_and_sanitized_http_errors`: `_DedupKey` 拡張パラメータ分離・HTTP エラーの `/tmp/...` パス非露出

### 2.5 Stage F 独立レビュー是正回帰テスト（6 件 — 6/6 PASS）

`TestStageFRegressions`:
- `test_audio_video_parser_wired_to_runtime_container_and_nested_video_payloads`: `AudioVideoAsrParser` と `AsrRuntimeContainer.transcribe_bytes` 直結（音声、ネスト `transcription` + `audioTrackIndex=1` 動画、無音動画 `VIDEO_NO_AUDIO_TRACK`）
- `test_worker_rpc_update_config_propagates_and_rolls_back_offline_mode`: ワーカー `_rpc_update_config` の各サブシステム伝播および適用失敗時の `offline_mode` ロールバック
- `test_worker_resolve_rt_owner_rejects_empty_user_and_cross_user`: `_resolve_rt_owner` の空 `user_id=""`・同一テナント他ユーザー・他テナント拒否
- `test_persisted_config_overrides_preserved_across_restart_and_second_patch`: 再起動および 2 回目 `PATCH` を跨ぐ永続オーバーライド保持
- `test_cancel_already_terminal_job_returns_200_cancelled_false_in_process`: 終了済みジョブへの `POST /v1/asr/jobs/{id}/cancel` が `200 {"cancelled": False, "state": "completed"}` を返却
- `test_shared_silero_vad_active_sessions_zero_after_http_and_early_error`: HTTP 文字起こし正常系および `TIMEOUT` / `AUDIO_TOO_LONG` 早期エラー後の `SharedSileroVadModel.active_sessions == 0`

## 3. マルチプロセス RPC E2E・フェイルオーバー・100 回ソーク実測結果

| 検証シナリオ | 検証内容 | 実測結果 |
| --- | --- | --- |
| **マルチプロセス API → RPC → 独立 ASR ワーカー E2E** | API プロセスと独立 Python ASR ワーカーを別プロセス起動（`API_PID != WORKER_PID`）し、HMAC-SHA256 署名付き RPC 経由で文字起こし実行 | **PASS**（ワーカー PID で推論実行、未署名/不正署名拒否） |
| **フェイルオーバー & 復旧** | ワーカー停止時の API 応答およびワーカー再起動後の自動復帰を確認 | **PASS**（停止中は `503 WORKER_UNAVAILABLE` を返却しインプロセスへ無断フォールバックしない。再起動後に正常復旧） |
| **100 回連続 VAD + ASR ソーク試験** | 同一 `SharedSileroVadModel` 配下で 100 回連続の VAD セッション生成・推論・解放を実施 | **PASS**（メモリドリフト **`+0.00 MiB`**、`active_sessions == 0`、`refcount == 0`） |

## 4. GitHub Actions CI ステータス（PR `#175` / Merge HEAD `6543ca616085341728547f4cae7e5ae559479335`）

| ワークフロー / ジョブ | 対象 SHA | Run ID | 結果 |
| --- | --- | --- | --- |
| **Backend CI (`Static checks`, `integration py3.12/3.13 core & e2e`, `cell-and-compose`, `compose-isolation`, `runtime-faults`)** | `a1d310d2335bfcd850233a7910a78d67df616dc3` | `48727760554` | **PASS** (8/8 jobs) |
| **Cross-Contract / Python-First Audit (`static-contracts`) & `conformance (b)`** | `a1d310d2335bfcd850233a7910a78d67df616dc3` | `48727760576` / `48727760594` | **PASS** (`11s` / `2m30s`) |
| **Docker ASR Product E2E (Worker RPC + Real Kanaria INT8)** | `a1d310d2335bfcd850233a7910a78d67df616dc3` | `48727760611` (Job `149789489168`) | **PASS** (`4m40s`; `aiagent/api:ci` 618MB / `aiagent/asr:ci` 745MB; cgroup peak `459.0 MiB / 768 MiB`; auth reject + failover + recovery verified) |
| **Docker-first CI 全ジョブ (`Compose/Seccomp`, `ARM64 Cross-Build`, `PG16`, `Real Production Compose E2E`) + Rust/Mobile + X Compat** | `a1d310d2335bfcd850233a7910a78d67df616dc3` | `48727760611` / `48727760529` / `48727760509` | **PASS** (**22/22 PASS, 0 FAIL**, 3 opt-in skipped) |

## R12 Real Docker Product E2E & Production Hardening Verification (`72e7f402` → `29fabbeb`)

- **R12 3/3 Independent Review PASS HEAD**: `8bc4d56cefe1ebc0bf1721adafe135beaa0305e3` (`PASS_0_P0_P1_P2` across Reviewers A, B, and C)
- **R12 Real Docker CI 12/12 PASS HEAD**: `72e7f4028530d796503047b984159b43b967c11d` ([Job `149858823871`](https://github.com/choko510/aiagent-md/actions/runs/48748678106/job/149858823871), `6m51s`, `12/12 PASS`)
- **R12 Final Code HEAD**: `29fabbeb86623ab930b3926bd33e7e704aae7dd3` (adds `APP_SCHEMA_VERSION = 68` + migration `0068` test alignment + `ruff format` fix)

### Production Defects Caught & Fixed by Real Docker CI
1. **Read-only model volume lock fallback (`232fa854`)**: `AsrModelManager._model_lock()` now falls back to `tempfile.gettempdir()/aiagent-asr-model-locks-<uid>/<digest>` when `/var/lib/aiagent/asr-models` is mounted `:ro` (`EROFS`/`EACCES`/`EPERM`). Covered by `test_r12_model_manager_supports_readonly_cache_dir`.
2. **Production API WebSocket runtime dependency (`b1757771`)**: Added `"websockets>=14.0"` to `backend/packages/api/pyproject.toml` (already pinned at `17.4` in `backend/uv.lock`) so `/v1/asr/realtime` works inside `aiagent/api`.
3. **PostgreSQL 16 `agent.mmi_artifacts` format constraint (`ce7aa635`, `29fabbeb`)**: Added reversible migration `0068_mmi_artifacts_audio_video_formats.{up,down}.sql` and bumped `APP_SCHEMA_VERSION = 68` so production PostgreSQL accepts `wav`, `mp3`, `m4a`, `flac`, `ogg`, `webm`, `mp4`, `mkv`, `mov` in `detected_format`.

### Real Docker Product E2E (`12/12 PASS`, `--cpus=1 --memory=768m --memory-swap=768m --read-only`)
- **Direct Worker RPC Probe**: Unauthenticated RPC rejected (`RpcAuthError`); 7.071s WAV transcribed in 1.4732s (`RTF 0.2083`); cgroup `current=466.4 MiB`, `peak=467.1 MiB`, `limit=768.0 MiB`; worker stop → `WORKER_UNAVAILABLE` (no in-process fallback); restart → recovered.
- **Step 01 (`verify_images_and_api_isolation`, 0.23s)**: PASS (`apiOnnxruntimeAbsent: true`).
- **Step 02 (`prepare_secrets_models_and_fixtures`, 2.34s)**: PASS (`sampleJaBytes: 316140`, `sampleLongStressSeconds: 180`).
- **Step 03 (`boot_pg_migrate_worker_and_api`, 27.35s)**: PASS (PG16 + `aiagent/migrate` + `aiagent/api` in `AIAGENT_PROFILE=production` + hardened `aiagent/asr` PID 1 `ready`).
- **Step 04 (`direct_rpc_auth_and_isolation_probe`, 0.79s)**: PASS (`unauthenticatedRpcRejected: true`, `apiContainerOnnxruntimeAbsent: true`).
- **Step 05 (`authenticated_audio_and_video_uploads`, 2.34s)**: PASS (`unauthenticatedStatus: 401`, `wavModelId: kanaria-v1.0-int8`, `wavDurationSeconds: 9.877`, `videoHasAudioTrack: true`, `silentVideoHasAudioTrack: false`).
- **Step 06 (`async_job_and_sse_progress`, 0.04s)**: PASS (`hasProgressFields: true`, `finalState: completed`).
- **Step 07 (`mid_flight_cancellation`, 0.11s)**: PASS (`cancelled: true`, `cancelling` → `cancelled`).
- **Step 08 (`websocket_realtime_streaming`, 1.06s)**: PASS (`eventCount: 4`: `session_started`, `speech_started`, `speech_ended`, `utterance_final`).
- **Step 09 (`production_multimodal_and_agent_attachment`, 0.16s)**: PASS (`audioParseStatus: succeeded`, `contextChunkCount: 1`; non-ASR `.csv` rejected with `403 POLICY_DENIED`).
- **Step 10 (`cross_tenant_access_denial`, 0.04s)**: PASS (`asrGetJob: 404`, `asrJobEvents: 404`, `asrCancelJob: 404`, `mmiGetArtifact: 403`, `mmiGetContext: 403`).
- **Step 11 (`worker_crash_and_recovery`, 8.25s)**: PASS (`whileDownStatus: 503`, `postCrashJobState: failed`, `postCrashErrorCode: WORKER_RESTARTED`, `postCrashRetryable: true`, `recoveryStatus: 200`).
- **Step 12 (`low_memory_768m_1vcpu_stress`, 13.78s)**: PASS (`longAudioSeconds: 180`, `burstStatuses: [202, 202]`, cgroup `memory.current = 379,764,736 B` (`362.17 MiB`), **`memory.peak = 501,161,984 B` (`477.95 MiB`, `290.05 MiB` headroom below `768 MiB`)**, `memory.max = 805,306,368 B`, **`oom = 0`, `oom_kill = 0`**).

### Local Long-Form Low-Memory Benchmark (`tachibana.ogg`, `391.94 s`, 96 segments, 1,751 chars)
- Pre-R12 (R11): Peak `VmHWM = 769.33 MiB` (exceeded `768 MiB`)
- R12 1 vCPU (`taskset -c 0`): Peak `VmHWM = 546.55 MiB` (`221.45 MiB` headroom), Post-Job `VmRSS = 403.62 MiB`, Wall `43.80 s`, `RTF = 0.1118`
- R12 2 vCPU (`taskset -c 0,1`): Peak `VmHWM = 562.43 MiB` (`205.57 MiB` headroom), Post-Job `VmRSS = 404.76 MiB`, Wall `43.93 s`, `RTF = 0.1121`
